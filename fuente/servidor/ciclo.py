"""Un ciclo del bot de futuros y de la publicacion de la plataforma. Lo corre systemd cada 15 minutos (~/plataforma):

    python -m plataforma.servidor.ciclo              un ciclo: revisa stops, decide (una vez al dia), publica
    python -m plataforma.servidor.ciclo --probar     comprueba llaves y conexion, sin operar
    python -m plataforma.servidor.ciclo --reanudar   quita la pausa del freno del 30 %

Separado del bot de trading: otra carpeta, otra base de datos, otro Telegram. Solo lee la base del bot (para mostrarla).
"""
from __future__ import annotations

import dataclasses
import math
import sys
import time
import traceback
from datetime import datetime, timezone

import pandas as pd

from . import ajustes as aj
from . import bot_spot, estrategia as es, informe, publicar, rendimientos, tesoreria
from .almacen import Almacen, ahora_ms
from .aviso import Aviso
from .binance import Demo, ErrorBinance, Publico
from .cuenta import DemoCuenta, Papel

DIA = 86_400_000
MANT = 0.005   # margen de mantenimiento aproximado (para mostrar el precio de liquidacion)


def limpiar(x):
    """JSON sin NaN ni infinitos."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: limpiar(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [limpiar(v) for v in x]
    return x


from .mensajes import con_signo, num, pct, precio_txt, tarjeta  # noqa: E402


class BotFuturos:
    def __init__(self, cfg: aj.Ajustes, db: Almacen, pub: Publico, cuenta, aviso: Aviso, ahora: int | None = None):
        self.cfg, self.f, self.db, self.pub, self.cuenta, self.aviso = cfg, cfg.futuros, db, pub, cuenta, aviso
        self.ahora = ahora or ahora_ms()
        self.modo = cuenta.modo
        self.marcas: dict[str, float] = {}
        self.tasas: dict[str, float] = {}
        self.reglas: dict[str, dict] = {}
        self.errores: list[str] = []

    # ------------------------------------------------------------------ utilidades
    @property
    def hoy(self) -> str:
        return datetime.fromtimestamp(self.ahora / 1000, timezone.utc).strftime("%Y-%m-%d")

    @property
    def semana(self) -> str:
        y, w, _ = datetime.fromtimestamp(self.ahora / 1000, timezone.utc).isocalendar()
        return f"{y}-S{w:02d}"

    def abiertas(self) -> list[dict]:
        return self.db.abiertas(self.modo)

    def no_realizado(self, op: dict) -> float:
        """Resultado de la posicion si se cerrara ahora: lo que queda abierto + lo ya cobrado - comisiones - financiacion."""
        m = self.marcas.get(op["sym"], op["p_in"])
        return (op.get("parcial") or 0.0) + op["lado"] * op["cant"] * (m - op["p_in"]) - op["comision"] - op["financiacion"]

    def niveles(self, op: dict) -> dict:
        f, r = self.f, self.reglas.get(op["sym"], {"paso": 1e-3})
        return es.niveles(op, f.tp1_atr, f.tp1_frac, f.tp2_atr, f.tp2_frac, r["paso"])

    def patrimonio(self) -> float:
        """Todo lo del bot: capital + ganancia cerrada + posiciones abiertas + intereses del ahorro."""
        capital = self.db.get("capital", self.f.capital)
        return (capital + self.db.realizado(self.modo, self.db.get("inicio", 0)) + sum(self.no_realizado(o) for o in self.abiertas())
                + self.ahorro()["intereses"])

    # ---- ahorro de ganancias (marca de agua alta)
    def ahorro(self) -> dict:
        return self.db.get("ahorro") or {"depositos": 0.0, "intereses": 0.0, "t": None, "dias": {}, "movs": []}

    def operable(self) -> float:
        """Lo que el bot puede arriesgar: el patrimonio menos lo que ya esta guardado en ahorro."""
        a = self.ahorro()
        return self.patrimonio() - a["depositos"] - a["intereses"]

    def barrer_ganancias(self) -> float:
        """Una vez al dia: la ganancia CERRADA que supera lo ya guardado pasa a ahorro. Si despues hay perdidas, el ahorro no
        se toca; las ganancias nuevas primero reponen el capital y solo lo que sobre se guarda."""
        if not self.f.ahorro:
            return 0.0
        a = self.ahorro()
        realizado = self.db.realizado(self.modo, self.db.get("inicio", 0))
        monto = realizado - a["depositos"]
        if monto < 1.0:   # menos de 1 USDT espera al dia siguiente
            return 0.0
        a["depositos"] += monto
        a["movs"] = (a["movs"] + [[self.ahora, round(monto, 4)]])[-200:]
        a["t"] = a["t"] or self.ahora
        self.db.set("ahorro", a)
        saldo = a["depositos"] + a["intereses"]
        self.nota(tarjeta("🔒", f"Ganancia a ahorro · {con_signo(monto)} USDT", "La ganancia cerrada pasó a la zona segura: el bot ya no la arriesga",
                          [("Ahorro total", f"<b>{num(saldo)} USDT</b>"), ("Rinde", "interés de Simple Earn (se ve en Rendimientos)"),
                           ("Capital operando", f"<b>{num(self.operable())} USDT</b>")]))
        return monto

    def intereses_ahorro(self, tasa: dict | None) -> None:
        """Interes del ahorro desde la ultima vez, con la tasa de Simple Earn flexible (simulado en la cuenta demo)."""
        a = self.ahorro()
        saldo = a["depositos"] + a["intereses"]
        if not tasa or a["t"] is None:
            return
        dt = max(0, self.ahora - a["t"])
        if saldo > 0 and dt:
            tasa_anual = tesoreria.tasa_efectiva(tasa, saldo)
            g = saldo * tasa_anual * dt / (365 * DIA)
            a["intereses"] += g
            dia = time.strftime("%Y-%m-%d", time.gmtime(self.ahora / 1000))
            a["dias"][dia] = a["dias"].get(dia, 0.0) + g
            a["dias"] = dict(sorted(a["dias"].items())[-400:])
            a["tasa"] = tasa_anual
        a["t"] = self.ahora
        self.db.set("ahorro", a)

    def bruto(self) -> float:
        return sum(o["cant"] * self.marcas.get(o["sym"], o["p_in"]) for o in self.abiertas())

    def nota(self, texto: str, nivel: str = "info", telegram: bool = True) -> None:
        self.db.evento(texto, nivel)
        if telegram:
            self.aviso.enviar(texto)

    def nota_unica(self, clave: str, texto: str, nivel: str = "aviso", cada: int = 7 * DIA) -> None:
        """Un mismo problema (ej. «no pude abrir HYPE») va a Telegram una sola vez por periodo; en la pagina queda siempre."""
        vistos = self.db.get("avisos_vistos", {}) or {}
        enviar = vistos.get(clave, 0) < self.ahora - cada
        if enviar:
            vistos[clave] = self.ahora
            self.db.set("avisos_vistos", {k: v for k, v in vistos.items() if v >= self.ahora - 30 * DIA})
        self.nota(texto, nivel, telegram=enviar)

    # ------------------------------------------------------------------ ciclo
    def correr(self) -> None:
        self.cambio_de_modo()
        self.mercado()
        if self.db.get("pausa"):
            return
        self.cuenta.preparar()
        self.periodos()
        self.revisar_abiertas()
        if self.db.get("dia_procesado") != self.hoy:
            self.decidir_dia()
            self.barrer_ganancias()
            self.db.set("dia_procesado", self.hoy)
        self.freno_total()
        e = self.patrimonio()
        self.db.punto(e, self.bruto() / e if e > 0 else 0.0, len(self.abiertas()), self.ahora)

    def cambio_de_modo(self) -> None:
        antes = self.db.get("modo")
        if antes == self.modo:
            return
        if antes:
            for op in self.db.abiertas(antes):
                self.db.actualizar(op["id"], estado="archivada", motivo_out=f"Cambio de {antes} a {self.modo}")
            self.db.borrar_curva()
        capital = self.f.capital
        if self.modo == "demo":
            c = self.cuenta.cuenta() or {}
            if c.get("disponible") is not None and c["disponible"] < capital:
                capital = math.floor(c["disponible"])
            if capital < 50:
                raise RuntimeError(f"La billetera de futuros de la cuenta demo tiene {capital} USDT: no alcanza para operar. "
                                   "No transfieras desde Spot (lo usa el bot de trading); avísame y lo revisamos.")
        for k, v in (("modo", self.modo), ("inicio", self.ahora), ("capital", capital), ("pico", capital), ("dia_procesado", None),
                     ("periodo_dia", None), ("periodo_semana", None), ("pausa", None)):
            self.db.set(k, v)
        donde = "la cuenta demo de Binance (órdenes de verdad con dinero de práctica)" if self.modo == "demo" else \
            "papel: simulo con los precios reales de Binance, sin cuenta"
        self.nota(tarjeta("⚙️", "Bot de futuros encendido", f"Capital asignado: <b>{num(capital, 0)} USDT</b>",
                          [("Dónde", f"<b>{donde}</b>"), ("Decide", "<b>una vez al día</b>, al cierre de la vela diaria (7:00 p. m. de Colombia)"),
                           ("Cobra", f"<b>un tercio</b> a {num(self.f.tp1_atr, 2)} ATR (lo demás ya no puede perder) y "
                                     f"<b>un tercio del resto</b> a {num(self.f.tp2_atr, 0)} ATR; lo último corre libre"),
                           ("Ahorro", "la ganancia cerrada pasa <b>cada día</b> a la zona segura y deja de arriesgarse"),
                           ("Vigila", "<b>cada 15 minutos</b> los stops y los cobros")]))

    def mercado(self) -> None:
        idx = self.pub.indices()
        self.marcas = {s: float(x["markPrice"]) for s, x in idx.items()}
        self.tasas = {s: float(x.get("lastFundingRate") or 0) for s, x in idx.items()}
        guardado = self.db.get("contratos")
        if not guardado or guardado.get("dia") != self.hoy:
            guardado = {"dia": self.hoy, "reglas": es.contratos_validos(self.pub.info())}
            self.db.set("contratos", guardado)
        self.reglas = guardado["reglas"]

    def periodos(self) -> None:
        """Patrimonio al empezar el dia y la semana (para los frenos)."""
        e = self.patrimonio()
        for k, clave in (("periodo_dia", self.hoy), ("periodo_semana", self.semana)):
            p = self.db.get(k)
            if not p or p.get("id") != clave:
                self.db.set(k, {"id": clave, "eq": e})

    def bloqueo(self) -> str | None:
        e = self.patrimonio()
        d, s = self.db.get("periodo_dia") or {}, self.db.get("periodo_semana") or {}
        if d and e < d["eq"] * (1 - self.f.freno_diario):
            return f"Freno diario: hoy va {num(100 * (e / d['eq'] - 1), 1)} %. No abro más hasta mañana."
        if s and e < s["eq"] * (1 - self.f.freno_semanal):
            return f"Freno semanal: esta semana va {num(100 * (e / s['eq'] - 1), 1)} %. No abro más hasta el lunes."
        return None

    # ------------------------------------------------------------------ posiciones
    def revisar_abiertas(self) -> None:
        if self.modo == "demo":
            h = self.cuenta.huerfanas({o["sym"] for o in self.abiertas()})
            if h["canceladas"]:
                self.db.evento("Cancelé órdenes sueltas (sin posición) en " + ", ".join(s[:-4] for s in h["canceladas"]) + ".", "info")
            for sym in h["sin_registro"]:
                self.nota_unica(f"sin_registro:{sym}", tarjeta("⚠️", f"Posición sin registro · {sym[:-4]}",
                                "Hay una posición en Binance que el bot no abrió o no tiene anotada. No la toco: revísala en la app."))
        posiciones = self.cuenta.api.posiciones() if self.modo == "demo" else None
        for op in self.abiertas():
            pos = (posiciones or {}).get(op["sym"])
            if pos and not (op["p_in"] > 0):   # entrada sin precio confirmado: se toma el de Binance
                op["p_in"], op["cant"] = float(pos["entryPrice"]), abs(float(pos["positionAmt"]))
                self.db.actualizar(op["id"], p_in=op["p_in"], cant=op["cant"])
                self.db.evento(f"Corregí la entrada de {op['sym'][:-4]} con el precio de Binance: {precio_txt(op['p_in'])}.", "aviso")
            if op.get("cant_ini") is None:   # posicion abierta con el cerebro 1: pasa al cerebro 2
                op["cant_ini"], op["etapa"], op["parcial"] = op["cant"], 0, 0.0
                op["ids"]["stop_ini"] = op["stop"]
                self.db.actualizar(op["id"], cant_ini=op["cant"], etapa=0, parcial=0.0, ids=op["ids"])
            pagado = self.cuenta.financiacion(op, self.ahora)
            if pagado:
                op["financiacion"] += pagado
                self.db.actualizar(op["id"], financiacion=op["financiacion"], t_fin=self.ahora)
            marca = self.marcas.get(op["sym"], op["p_in"])
            nv = self.niveles(op)
            cerrada = False
            for f in self.cuenta.revisar(op, self.ahora, marca, posiciones, nv, op["ids"].get("stop_ini", op["stop"])):
                cerrada = self.aplicar(op, f, nv)
                if cerrada:
                    break
            if cerrada:
                continue
            self.db.actualizar(op["id"], ids=op["ids"])
            reglas = self.reglas.get(op["sym"])
            if not reglas:
                continue
            for _ in range(3):   # deja en Binance el stop y los cobros de la etapa; si un cobro se ejecuta, se aplica y se repite
                fills = self.cuenta.asegurar_ordenes(op, reglas, nv, op["stop"], marca)
                if getattr(self.cuenta, "ultimo_error", None):
                    self.nota_unica(f"stop:{op['sym']}", tarjeta("⚠️", f"Stop rechazado · {op['sym'][:-4]}", self.cuenta.ultimo_error +
                                    ". Por seguridad cerré lo que quedaba abierto."), "error", DIA)
                    self.cuenta.ultimo_error = None
                for f in fills:
                    cerrada = self.aplicar(op, f, nv)
                    if cerrada:
                        break
                if cerrada or not fills:
                    break
            if not cerrada:
                self.db.actualizar(op["id"], ids=op["ids"])

    def aplicar(self, op: dict, f: dict, nv: dict) -> bool:
        """Aplica un cobro parcial (nueva etapa y nuevo stop) o el cierre. Devuelve True si la posicion quedo cerrada."""
        if f["tipo"] in ("stop", "fuera"):
            motivo = "Tocó el stop" if f["tipo"] == "stop" else "Binance la cerró (sin detalle del precio)"
            if f["tipo"] == "stop" and (op.get("etapa") or 0) >= 1:
                motivo = "Tocó el stop protegido (ya había cobrado)"
            self.registrar_cierre(op, f["p"], f["com"], motivo, f["t"])
            return True
        l, base = op["lado"], op["sym"][:-4]
        bruto = l * f["q"] * (f["p"] - op["p_in"])
        op["parcial"] = (op.get("parcial") or 0.0) + bruto
        op["comision"] += f["com"]
        op["cant"] = max(0.0, op["cant"] - f["q"])
        antes = op.get("etapa") or 0
        if f["tipo"] != "parcial":
            op["etapa"] = max(antes, 1 if f["tipo"] == "tp1" else 2)
            op["stop"] = nv["stop1"] if op["etapa"] == 1 else nv["stop2"]
        self.db.actualizar(op["id"], parcial=op["parcial"], comision=op["comision"], cant=op["cant"], etapa=op.get("etapa") or 0,
                           stop=op["stop"], ids=op["ids"])
        if op["cant"] <= 1e-12:
            self.registrar_cierre(op, f["p"], 0.0, "Cobró todo", f["t"])
            return True
        if f["tipo"] == "parcial" or op["etapa"] == antes:   # un pedazo de un cobro ya avisado: solo queda en la pagina
            self.db.evento(f"Binance cobró otro pedazo de {base}: {num(f['q'], 6)} a {precio_txt(f['p'])} ({con_signo(bruto - f['com'])} USDT).", "info")
            return False
        neto = bruto - f["com"]
        escalon = "1.er" if op["etapa"] == 1 else "2.º"
        filas = [("Cerré", f"<b>{num(100 * f['q'] / (op.get('cant_ini') or f['q']), 0)} %</b> a {precio_txt(f['p'])} (entrada {precio_txt(op['p_in'])})")]
        if op["etapa"] == 1:
            filas += [("Lo que queda", "<b>ya no puede perder</b>: stop en la entrada"),
                      ("Próximo cobro", f"<b>{precio_txt(nv['tp2'])}</b> ({pct(nv['tp2'] / f['p'] - 1)})")]
        else:
            filas += [("Lo que queda", f"<b>ganancia asegurada</b>: stop en {precio_txt(op['stop'])}"), ("Después", "corre libre")]
        self.nota(tarjeta("🔒", f"Cobro · {base} · {con_signo(neto)} USDT", f"{escalon} escalón de {'largo' if l > 0 else 'corto'}", filas))
        return False

    def registrar_cierre(self, op: dict, p_out: float, com_out: float, motivo: str, t_out: int | None = None) -> float:
        com = op["comision"] + com_out
        pnl = (op.get("parcial") or 0.0) + op["lado"] * op["cant"] * (p_out - op["p_in"]) - com - op["financiacion"]
        self.db.actualizar(op["id"], estado="cerrada", t_out=t_out or self.ahora, p_out=p_out, motivo_out=motivo, comision=com, pnl=pnl)
        base, lado = op["sym"][:-4], "LARGO" if op["lado"] > 0 else "CORTO"
        pct_op = pnl / ((op.get("cant_ini") or op["cant"]) * op["p_in"])
        icono = "✅" if pnl > 0 else "🔻"
        e, capital = self.patrimonio(), self.db.get("capital", self.f.capital)
        dias = max(0.0, ((t_out or self.ahora) - op["t_in"]) / DIA)
        filas = [("Entrada → salida", f"<b>{precio_txt(op['p_in'])} → {precio_txt(p_out)}</b>"), ("Motivo", f"<b>{motivo}</b>")]
        if op.get("parcial"):
            filas.append(("Incluye cobros previos", f"<b>{con_signo(op['parcial'])} USDT</b>"))
        filas.append(("Patrimonio", f"<b>{num(e)} USDT</b> ({pct(e / capital - 1, 2)} desde el inicio)"))
        self.nota(tarjeta(icono, f"Cierre · {base} · {con_signo(pnl)} USDT",
                          f"<b>{pct(pct_op)}</b> · {lado.lower()} de {num(dias, 1)} días", filas,
                          [f"Comisiones {num(com)} USDT · financiación {con_signo(-op['financiacion'])} USDT"]))
        return pnl

    def cerrar(self, op: dict, motivo: str) -> None:
        try:
            r = self.cuenta.cerrar(op, self.marcas.get(op["sym"], op["p_in"]), self.reglas.get(op["sym"], {"paso": 1e-3, "tick": 1e-4}))
        except ErrorBinance as e:
            self.nota(tarjeta("⚠️", f"No pude cerrar {op['sym'][:-4]}", f"Binance respondió: {e.msg}. Lo intento en el próximo ciclo; el stop sigue en Binance."), "error")
            return
        self.registrar_cierre(op, r["p_out"], r["comision"], motivo)

    def abrir(self, m: es.Moneda, lado: int, motivo: str) -> bool:
        reglas = self.reglas.get(m.sym)
        if not reglas:
            return False
        precio = self.marcas.get(m.sym, m.precio)
        m = dataclasses.replace(m, precio=precio)   # el tamaño y el stop se calculan con el precio de ahora
        e = self.operable()   # el ahorro no se arriesga
        cant, stop, porque = es.tamano(e, self.bruto(), m, lado, reglas, self.f.riesgo, self.f.stop_atr, self.f.peso_max, self.f.exposicion_max)
        if porque:
            self.db.evento(f"No abrí {m.sym[:-4]}: {porque}.", "info")
            return False
        if self.modo == "demo":
            c = self.cuenta.cuenta() or {}
            if c.get("disponible") is not None and cant * precio / self.f.apalancamiento > c["disponible"] * 0.95:
                self.nota(f"No abrí {m.sym[:-4]}: no hay margen libre suficiente en la cuenta demo.", "aviso")
                return False
        try:
            r = self.cuenta.abrir(m.sym, lado, cant, stop, reglas, precio, self.f.apalancamiento)
        except (ErrorBinance, RuntimeError) as ex:
            self.nota_unica(f"abrir:{m.sym}", tarjeta("⚠️", f"No pude abrir {m.sym[:-4]}",
                            f"Binance respondió: {getattr(ex, 'msg', None) or ex}. Lo reintento cada día; este aviso no se repite en 7 días."), "error")
            return False
        r["ids"]["stop_ini"] = stop
        op_id = self.db.abrir(modo=self.modo, sym=m.sym, lado=lado, t_in=self.ahora, p_in=r["p_in"], cant=r["cant"], stop=stop, atr=m.atr,
                              motivo_in=motivo, comision=r["comision"], financiacion=0.0, t_fin=self.ahora, ids=r["ids"],
                              cant_ini=r["cant"], etapa=0, parcial=0.0)
        op = next(o for o in self.abiertas() if o["id"] == op_id)
        nv = self.niveles(op)
        try:   # registra en Binance los dos cobros (el stop ya quedo puesto al abrir)
            for f in self.cuenta.asegurar_ordenes(op, reglas, nv, stop, r["p_in"]):
                self.aplicar(op, f, nv)
            self.db.actualizar(op["id"], ids=op["ids"])
        except ErrorBinance as ex:
            self.db.evento(f"No pude registrar los cobros de {m.sym[:-4]} ({ex.msg}); lo reintento en el próximo ciclo.", "aviso")
        nominal = r["cant"] * r["p_in"]
        riesgo = r["cant"] * abs(r["p_in"] - stop)
        liq = r["p_in"] * (1 - lado * (1 / self.f.apalancamiento - MANT))
        p_in = r["p_in"]
        self.nota(tarjeta("🟢" if lado > 0 else "🔴", f"{'Largo' if lado > 0 else 'Corto'} · {m.sym[:-4]}",
                          f"{'Apuesto a que sube' if lado > 0 else 'Apuesto a que baja'} · entrada <b>{precio_txt(p_in)}</b>",
                          [("Tamaño", f"<b>{num(nominal)} USDT</b> (pongo {num(nominal / self.f.apalancamiento)} con {self.f.apalancamiento}x)"),
                           ("Stop", f"<b>{precio_txt(stop)}</b> ({pct(stop / p_in - 1)}) · si lo toca pierdo ~{num(riesgo)} USDT"),
                           ("1.er cobro", f"<b>{precio_txt(nv['tp1'])}</b> ({pct(nv['tp1'] / p_in - 1)}) · un tercio"),
                           ("2.º cobro", f"<b>{precio_txt(nv['tp2'])}</b> ({pct(nv['tp2'] / p_in - 1)}) · la mitad del resto")],
                          [f"Por qué: {motivo}", f"Liquidación: {precio_txt(liq)} (mucho más lejos que el stop)"]))
        return True

    # ------------------------------------------------------------------ decision diaria
    def universo(self) -> list[str]:
        mes = self.hoy[:7]
        g = self.db.get("universo")
        if g and g.get("mes") == mes and g.get("lista"):
            return g["lista"]
        ticks = [t for t in self.pub.tickers24() if t["symbol"] in self.reglas]
        cands = [t["symbol"] for t in sorted(ticks, key=lambda t: -float(t["quoteVolume"]))[:40]]
        vol = {}
        for s in cands:
            df = es.velas_df(self.pub.velas(s, "1d", 200), self.ahora)
            vol[s] = df["qv"]
        inicio = pd.Timestamp(mes + "-01")
        lista = es.universo(vol, inicio, self.f.universo, self.f.ventana_volumen, self.f.historia_min)
        self.db.set("universo", {"mes": mes, "lista": lista})
        self.nota("Monedas del mes en futuros: " + ", ".join(s[:-4] for s in lista), telegram=bool(g))
        return lista

    def decidir_dia(self) -> None:
        f = self.f
        btc = es.filtro_btc(es.velas_df(self.pub.velas("BTCUSDT", "1d", 200), self.ahora), f.filtro_dias)
        uni = self.universo()
        abiertas = {o["sym"]: o for o in self.abiertas()}
        monedas = {}
        for s in dict.fromkeys(uni + list(abiertas)):
            m = es.moneda(s, es.velas_df(self.pub.velas(s, "1d", 200), self.ahora), f.canal_entrada, f.canal_salida)
            if m:
                monedas[s] = m
        # 1) salidas
        for s, op in abiertas.items():
            motivo = es.motivo_salida(monedas.get(s), op["lado"], btc, s in uni, f.canal_salida, f.filtro_dias)
            if motivo:
                self.cerrar(op, motivo)
        # 2) entradas, en orden de volumen
        bloqueo = self.bloqueo()
        abiertas = {o["sym"] for o in self.abiertas()}
        for s in uni:
            m = monedas.get(s)
            lado = es.objetivo(m, btc, True, f.filtro_mercado) if m else 0
            if not lado or s in abiertas:
                continue
            if bloqueo:
                self.nota(f"No abrí {s[:-4]}: {bloqueo}", "aviso", telegram=False)
                continue
            if len(abiertas) >= f.max_posiciones:
                break
            if self.abrir(m, lado, es.motivo_entrada(m, lado, f.canal_entrada, f.filtro_dias)):
                abiertas.add(s)
        # 3) radar para la pagina y resumen del dia
        self.db.set("radar", {"t": self.ahora, "btc": btc, "universo": uni,
                              "filtro": f.filtro_mercado,
                              "monedas": [{**monedas[s].dict(), "objetivo": es.objetivo(monedas[s], btc, True, f.filtro_mercado)}
                                          for s in uni if s in monedas]})
        self.resumen_dia(btc)

    def resumen_dia(self, btc: dict) -> None:
        e, capital = self.patrimonio(), self.db.get("capital", self.f.capital)
        abiertas = self.abiertas()
        d, filtro = btc["distancia"], self.f.filtro_mercado
        modo = "solo largos" if d > filtro else "solo cortos" if d < -filtro else "indeciso: no abro nuevas"
        etapas = [o.get("etapa") or 0 for o in abiertas]
        hoy0 = (self.ahora // DIA) * DIA
        cobros = sum(1 for x in self.db.eventos(100) if x["t"] >= hoy0 - DIA and "Cobro ·" in x["texto"])
        filas = [("Mercado", f"<b>{modo}</b> (Bitcoin {pct(d)} frente a su media de {self.f.filtro_dias} días)"),
                 ("Abiertas", f"<b>{len(abiertas)}</b>" + (f" · {sum(x >= 1 for x in etapas)} ya sin riesgo" if abiertas else "")),
                 ("Cobros en 24 h", f"<b>{cobros}</b>")]
        etiqueta = {0: "esperando el 1.er cobro", 1: "1/3 cobrado, sin riesgo", 2: "ganancia asegurada"}
        detalle = [f"{o['sym'][:-4]} {'↑' if o['lado'] > 0 else '↓'} {con_signo(self.no_realizado(o))} USDT · {etiqueta.get(o.get('etapa') or 0, '')}"
                   for o in abiertas]
        self.aviso.enviar(tarjeta("📊", "Resumen del día", f"<b>{num(e)} USDT</b> · {pct(e / capital - 1, 2)} desde el inicio", filas, detalle))

    def freno_total(self) -> None:
        e = self.patrimonio()
        pico = max(self.db.get("pico") or e, e)
        self.db.set("pico", pico)
        if e <= pico * (1 - self.f.freno_total):
            for op in self.abiertas():
                self.cerrar(op, f"Freno del {int(100 * self.f.freno_total)} %")
            self.db.set("pausa", {"t": self.ahora, "eq": e, "pico": pico})
            self.nota(tarjeta("🛑", f"Freno del {int(100 * self.f.freno_total)} %", "Cerré todo y me detuve para proteger el capital",
                              [("Patrimonio", f"de <b>{num(pico)}</b> a <b>{num(e)} USDT</b>"),
                               ("Para reanudar", "hay que pedirlo; antes se revisa qué pasó")]), "error")

    # ------------------------------------------------------------------ estado para la pagina
    def estado(self) -> dict:
        capital, inicio = self.db.get("capital", self.f.capital), self.db.get("inicio", self.ahora)
        e = self.patrimonio()
        apal = self.f.apalancamiento
        abiertas = [{**{k: o[k] for k in ("sym", "lado", "t_in", "p_in", "cant", "stop", "atr", "motivo_in", "comision", "financiacion")},
                     "precio": self.marcas.get(o["sym"]), "pnl": self.no_realizado(o), "tasa": self.tasas.get(o["sym"]),
                     "liq": o["p_in"] * (1 - o["lado"] * (1 / apal - MANT)), "etapa": o.get("etapa") or 0, "parcial": o.get("parcial") or 0.0,
                     "cant_ini": o.get("cant_ini") or o["cant"], **{k: v for k, v in self.niveles(o).items() if k in ("tp1", "tp2")}}
                    for o in self.abiertas()]
        cerradas = [{**{k: o[k] for k in ("sym", "lado", "t_in", "p_in", "t_out", "p_out", "motivo_in", "motivo_out", "pnl", "comision", "financiacion")},
                     "pct": o["pnl"] / (o["cant"] * o["p_in"])} for o in self.db.cerradas(self.modo, inicio, 200)]
        gan = [o["pnl"] for o in cerradas if o["pnl"] > 0]
        per = [o["pnl"] for o in cerradas if o["pnl"] <= 0]
        # curva: cada punto de las ultimas 48 h; antes, uno por cada 4 horas
        crudo = self.db.curva(inicio)
        curva, ult = [], None
        for t, eq, _x, _n in crudo:
            if t >= self.ahora - 2 * DIA or ult is None or t - ult >= 4 * 3600_000:
                curva.append([t, round(eq, 4)])
                ult = t
        pico = self.db.get("pico", capital)
        manana = (self.ahora // DIA + 1) * DIA + 5 * 60_000
        return {
            "modo": self.modo, "inicio": inicio, "capital": capital, "patrimonio": e, "pico": pico, "caida": 1 - e / pico if pico else 0,
            "realizado": self.db.realizado(self.modo, inicio), "no_realizado": sum(o["pnl"] for o in abiertas),
            "bloqueo": self.bloqueo(), "pausa": self.db.get("pausa"), "proxima_decision": manana,
            "abiertas": abiertas, "cerradas": cerradas,
            "stats": {"n": len(cerradas), "ganadas": len(gan), "bruto_gan": sum(gan), "bruto_per": sum(per),
                      "pf": (sum(gan) / -sum(per)) if per and sum(per) < 0 else None,
                      "comisiones": sum(o["comision"] for o in cerradas), "financiacion": sum(o["financiacion"] for o in cerradas)},
            "curva": curva, "radar": self.db.get("radar"), "eventos": self.db.eventos(40),
            "telegram": self.aviso.activo,
            "reglas": {k: getattr(self.f, k) for k in ("apalancamiento", "riesgo", "stop_atr", "canal_entrada", "canal_salida", "filtro_dias",
                                                       "universo", "freno_diario", "freno_semanal", "freno_total", "max_posiciones",
                                                       "tp1_atr", "tp1_frac", "tp2_atr", "tp2_frac", "filtro_mercado", "ahorro")},
            "cuenta": self.cuenta.cuenta() if self.modo == "demo" else None,
            "operable": self.operable(),
            "ahorro": self._ahorro_publico(),
        }

    def _ahorro_publico(self) -> dict:
        a = self.ahorro()
        saldo = a["depositos"] + a["intereses"]
        return {"activo": self.f.ahorro, "modo": "simulado" if self.modo == "demo" else self.modo, "saldo": saldo,
                "depositos": a["depositos"], "intereses": a["intereses"], "tasa": a.get("tasa"), "desde": a["t"],
                "movs": a["movs"][-30:], "dias": [[k, round(v, 6)] for k, v in a["dias"].items()][-90:]}


def respaldar(db: Almacen, raiz, aviso: Aviso, hoy: str, nombre: str = "futuros") -> None:
    """Sin copias en el servidor (pedido del dueño, 21-nov-2026): los lunes se hace una copia, se envia al chat de
    Telegram de futuros y se borra en el acto."""
    if db.get("copia_dia") == hoy:
        return
    db.set("copia_dia", hoy)
    if datetime.strptime(hoy, "%Y-%m-%d").weekday() != 0 or not aviso.activo:
        return
    import tempfile
    from pathlib import Path
    ruta = db.copia(Path(tempfile.gettempdir()) / f"{nombre}_{hoy}.db")
    try:
        aviso.enviar_archivo(ruta, f"Copia semanal de la base de {nombre} ({hoy}). Guárdala; en el servidor no queda ninguna.")
    finally:
        ruta.unlink(missing_ok=True)


def informe_mensual(cfg, db: Almacen, pub: Publico, aviso: Aviso, ahora: int, hoy: str, forzar: bool = False) -> dict | None:
    """El dia 1 de cada mes: informe del mes anterior a Telegram (y a la pagina). Con forzar: el mes en curso, parcial."""
    if forzar:
        mes, parcial = hoy[:7], True
    else:
        mes, parcial = informe.mes_anterior(hoy), False
        if hoy[8:10] != "01" or db.get("informe_mes") == mes:
            return None
    desde, hasta = informe.limites_mes(mes)
    btc = None
    try:
        k = [x for x in pub.velas("BTCUSDT", "1d", 40) if desde <= int(x[0]) < hasta]
        if k:
            btc = float(k[-1][4]) / float(k[0][1]) - 1
    except Exception:  # noqa: BLE001
        pass
    earn = next((o for o in ((db.get("rendimientos") or {}).get("datos") or {}).get("opciones", []) if o.get("id") == "binance_earn"), None)
    fijo = (earn or {}).get("fijo") or {}
    inf = informe.armar(db, cfg.publicar.bot_db, mes, ahora, btc, (earn or {}).get("apy"), parcial, fijo.get("extra"), fijo.get("extra_hasta"))
    inf["texto"] = informe.texto(inf)
    aviso.enviar(inf["texto"], cabecera="")
    db.set("informe", limpiar(inf))
    if not parcial:
        db.set("informe_mes", mes)
    return inf


def armar(raiz=aj.RAIZ):
    cfg = aj.cargar()
    ll = aj.llaves()
    pub = Publico()
    if ll.get("FUT_API_KEY") and ll.get("FUT_API_SECRET"):
        cuenta = DemoCuenta(Demo(ll["FUT_API_KEY"], ll["FUT_API_SECRET"]))
    else:
        cuenta = Papel(pub, cfg.futuros.comision_papel, cfg.futuros.deslizamiento_papel)
    aviso = Aviso(ll.get("FUT_TG_TOKEN"), ll.get("FUT_TG_CHAT"), cuenta.modo)
    db = Almacen(raiz / "datos" / "futuros.db")
    return cfg, db, pub, cuenta, aviso


def main(argv: list[str]) -> int:
    import fcntl
    raiz = aj.RAIZ
    raiz.mkdir(parents=True, exist_ok=True)
    cerrojo = open(raiz / ".ciclo.lock", "w")
    try:
        fcntl.flock(cerrojo, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Otro ciclo sigue corriendo")
        return 0
    cfg, db, pub, cuenta, aviso = armar(raiz)
    if "--reanudar" in argv:
        db.set("pausa", None)
        db.set("pico", None)
        db.evento("Reanudado por pedido del dueño.", "aviso")
        print("Reanudado")
        return 0
    if "--probar" in argv:
        print("Modo:", cuenta.modo, "· Telegram:", "sí" if aviso.activo else "no")
        if cuenta.modo == "demo":
            cuenta.preparar()
            c = cuenta.cuenta()
            print(f"Cuenta demo de futuros: billetera {c['billetera']:.2f} USDT, disponible {c['disponible']:.2f}")
        if aviso.activo:
            print("Telegram:", "enviado" if aviso.enviar("Prueba de conexión: los avisos de futuros llegan a este chat.") else "FALLÓ")
        return 0
    bot = BotFuturos(cfg, db, pub, cuenta, aviso)
    if "--informe" in argv:   # informe del mes en curso, a pedido
        inf = informe_mensual(cfg, db, pub, aviso, bot.ahora, bot.hoy, forzar=True)
        print(inf["texto"])
        return 0
    t0 = time.time()
    try:
        bot.correr()
    except Exception as e:  # noqa: BLE001 - el error se registra y se avisa (como mucho una vez por hora)
        traceback.print_exc()
        texto = f"⚠️ Error en el ciclo de futuros: {type(e).__name__}: {str(e)[:200]}"
        db.evento(texto, "error")
        ultimo = db.get("ultimo_aviso_error", {}) or {}
        if not isinstance(ultimo, dict) or ultimo.get("texto") != texto or ultimo.get("t", 0) < bot.ahora - DIA:
            aviso.enviar(texto)
            db.set("ultimo_aviso_error", {"texto": texto, "t": bot.ahora})
    # publicacion (aunque el ciclo haya fallado: la pagina muestra el error)
    estado = {"actualizado": ahora_ms(), "version": 1}
    try:
        estado["futuros"] = bot.estado()
    except Exception as e:  # noqa: BLE001
        estado["futuros"] = {"error": str(e)[:200]}
    try:
        estado["bot"] = bot_spot.resumen(cfg.publicar.bot_db)
    except Exception as e:  # noqa: BLE001
        estado["bot"] = {"error": str(e)[:200]}
    r = db.get("rendimientos")
    if not r or r.get("dia") != bot.hoy:
        try:
            r = {"dia": bot.hoy, "datos": rendimientos.resumen()}
            db.set("rendimientos", r)
        except Exception:  # noqa: BLE001
            pass
    estado["rendimientos"] = (r or {}).get("datos")
    tdb = Almacen(raiz / "datos" / "tesoreria.db")   # base propia de la tesoreria
    try:
        t = tdb.get("tasas")
        if not t or t.get("dia") != bot.hoy:
            t = {"dia": bot.hoy, "datos": tesoreria.tasas()}
            tdb.set("tasas", t)
        T = tesoreria.Tesoreria(tdb)
        T.ciclo(bot_spot.caja(cfg.publicar.bot_db), t["datos"].get("USDT"), bot.ahora)
        bot.intereses_ahorro(t["datos"].get("USDT"))
        estado["tesoreria"] = {**(T.estado() or {}), "tasas": t["datos"]}
        if isinstance(estado.get("futuros"), dict) and "ahorro" in estado["futuros"]:
            estado["futuros"]["ahorro"] = bot._ahorro_publico()
    except Exception as e:  # noqa: BLE001
        tdb.evento(f"No pude actualizar la tesorería: {type(e).__name__}: {e}", "aviso")
    try:
        informe_mensual(cfg, db, pub, aviso, bot.ahora, bot.hoy)
    except Exception as e:  # noqa: BLE001
        db.evento(f"No pude armar el informe mensual: {type(e).__name__}: {e}", "aviso")
    estado["informe"] = {k: v for k, v in (db.get("informe") or {}).items() if k != "texto"} or None
    try:
        respaldar(db, raiz, aviso, bot.hoy)
        respaldar(Almacen(raiz / "datos" / "tesoreria.db"), raiz, aviso, bot.hoy, nombre="tesoreria")
    except Exception as e:  # noqa: BLE001 - un respaldo fallido se registra, no detiene nada
        db.evento(f"No pude hacer la copia de la base: {e}", "aviso")
    fallo = publicar.publicar(limpiar(estado), raiz / "publicacion", cfg.publicar.repositorio, cfg.publicar.rama, cfg.publicar.llave)
    print(f"Ciclo {cuenta.modo} en {time.time() - t0:.1f} s · publicación: {fallo or 'OK'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
