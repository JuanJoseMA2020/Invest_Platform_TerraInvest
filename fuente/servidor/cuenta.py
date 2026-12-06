"""Donde se ejecutan las ordenes. Dos versiones con la misma forma:

  Papel  sin llaves: simula con los precios reales de Binance (comision, deslizamiento, stops, cobros y financiacion).
  Demo   con llaves: ordenes de verdad en la cuenta Demo de Binance; el stop y los cobros quedan registrados en Binance.

Cada posicion tiene un stop y hasta dos tomas de ganancia parciales. `revisar` devuelve, en orden, lo que se ejecuto desde
la ultima vez (cobro 1, cobro 2, un pedazo de cobro, stop); el bot lo aplica uno por uno. En la demo manda Binance: la
cantidad abierta alli es la verdad.
"""
from __future__ import annotations

import math
import time

from .binance import Demo, ErrorBinance, Publico

QUINCE_MIN = 900_000


def texto_num(x: float, paso: float) -> str:
    dec = max(0, -int(math.floor(math.log10(paso)))) if paso < 1 else 0
    return f"{x:.{dec}f}"


def _cruzo(lado: int, alto: float, bajo: float, nivel: float, a_favor: bool) -> bool:
    """¿El precio toco `nivel`? a_favor=True para cobros (arriba en largos), False para stops (abajo en largos)."""
    if (lado > 0) == a_favor:
        return alto >= nivel
    return bajo <= nivel


class Papel:
    modo = "papel"

    def __init__(self, pub: Publico, comision: float, desliz: float):
        self.pub, self.com, self.desliz = pub, comision, desliz

    def preparar(self) -> None:
        pass

    def cuenta(self) -> dict | None:
        return None

    def abrir(self, sym: str, lado: int, cant: float, stop: float, reglas: dict, precio: float, apal: int) -> dict:
        p = precio * (1 + lado * self.desliz)
        return {"p_in": p, "cant": cant, "comision": cant * p * self.com, "ids": {}}

    def cerrar(self, op: dict, precio: float, reglas: dict) -> dict:
        p = precio * (1 - op["lado"] * self.desliz)
        return {"p_out": p, "comision": op["cant"] * p * self.com}

    def _fill(self, tipo, lado, nivel, apertura, q, t, gap_peor):
        px = (min(apertura, nivel) if lado > 0 else max(apertura, nivel)) if gap_peor else (max(apertura, nivel) if lado > 0 else min(apertura, nivel))
        px *= 1 - lado * self.desliz
        return {"tipo": tipo, "p": px, "q": q, "com": q * px * self.com, "t": t}

    def revisar(self, op: dict, ahora: int, precio: float, posiciones=None, nv: dict | None = None, stop_ini: float | None = None) -> list[dict]:
        """Recorre las velas de 15 minutos desde la ultima revision. En cada vela: primero el stop (lo peor), luego los cobros."""
        lado = op["lado"]
        etapa, cant, stop = op.get("etapa") or 0, op["cant"], op["stop"]
        fills: list[dict] = []

        def paso(o, h, lo, t) -> bool:   # True si la posicion quedo cerrada
            nonlocal etapa, cant, stop
            if _cruzo(lado, h, lo, stop, a_favor=False):
                fills.append(self._fill("stop", lado, stop, o, cant, t, gap_peor=True))
                return True
            if nv and etapa == 0 and nv["q1"] > 0 and _cruzo(lado, h, lo, nv["tp1"], a_favor=True):
                fills.append(self._fill("tp1", lado, nv["tp1"], o, nv["q1"], t, gap_peor=False))
                cant, etapa, stop = cant - nv["q1"], 1, nv["stop1"]
            if nv and etapa == 1 and nv["q2"] > 0 and _cruzo(lado, h, lo, nv["tp2"], a_favor=True):
                fills.append(self._fill("tp2", lado, nv["tp2"], o, nv["q2"], t, gap_peor=False))
                cant, etapa, stop = cant - nv["q2"], 2, nv["stop2"]
            return cant <= 1e-12

        # se revisan velas completas que empezaron despues de la entrada (la vela de la entrada tiene precios de antes)
        desde = op["ids"].get("rev") or (op["t_in"] // QUINCE_MIN + 1) * QUINCE_MIN
        if desde < ahora:
            for v in self.pub.velas(op["sym"], "15m", 1000, desde):
                if int(v[0]) < desde or int(v[6]) >= ahora:
                    continue
                if paso(float(v[1]), float(v[2]), float(v[3]), int(v[6])):
                    return fills
                op["ids"]["rev"] = int(v[6]) + 1
        paso(precio, precio, precio, ahora)
        if not op["ids"].get("rev"):
            op["ids"]["rev"] = desde
        return fills

    def financiacion(self, op: dict, ahora: int) -> float:
        """Lo que la posicion pago (+) o cobro (-) de financiacion desde la ultima vez."""
        desde = (op.get("t_fin") or op["t_in"]) + 1
        pagado = 0.0
        for f in self.pub.financiacion(op["sym"], desde):
            if int(f["fundingTime"]) <= ahora:
                pagado += op["lado"] * op["cant"] * float(f.get("markPrice") or op["p_in"]) * float(f["fundingRate"])
        return pagado

    def asegurar_ordenes(self, op: dict, reglas: dict, nv: dict, stop: float, precio: float) -> list[dict]:
        return []   # en papel, los cobros y el stop los vigila `revisar`

    def huerfanas(self, del_bot: set[str]) -> dict:
        return {"canceladas": [], "sin_registro": []}


class DemoCuenta:
    modo = "demo"

    espera = 3   # segundos para dejar terminar una orden que Binance ejecuta en pedazos

    def __init__(self, api: Demo):
        self.api = api
        self.ultimo_error: str | None = None

    def preparar(self) -> None:
        self.api.sincronizar()
        self.api.un_sentido()

    def cuenta(self) -> dict | None:
        a = self.api.cuenta()
        return {"billetera": float(a["totalWalletBalance"]), "disponible": float(a["availableBalance"]),
                "no_realizado": float(a["totalUnrealizedProfit"])}

    def _llenado(self, sym: str, orden: dict, desde: int) -> tuple[float, float, float]:
        """(precio medio, cantidad, comision en USDT) de una orden a mercado ya ejecutada."""
        p, q = float(orden.get("avgPrice") or 0), float(orden.get("executedQty") or 0)
        for _ in range(8):   # la cuenta demo a veces responde antes de ejecutar: se espera el llenado
            if p > 0 and q > 0:
                break
            time.sleep(1)
            o = self.api.orden(sym, orden.get("orderId"))
            p, q = float(o.get("avgPrice") or 0), float(o.get("executedQty") or 0)
        if not (p > 0 and q > 0):   # ultimo recurso: la posicion que Binance tiene abierta
            pos = self.api.posiciones().get(sym)
            if not pos:
                raise RuntimeError("Binance no confirmó el llenado de la orden")
            p, q = float(pos["entryPrice"]), abs(float(pos["positionAmt"]))
        com = 0.0
        try:
            for t in self.api.operaciones(sym, desde):
                if t.get("orderId") == orden.get("orderId"):
                    com += float(t["commission"]) if t.get("commissionAsset") == "USDT" else 0.0
        except ErrorBinance:
            com = p * q * 0.0005
        return p, q, com

    def abrir(self, sym: str, lado: int, cant: float, stop: float, reglas: dict, precio: float, apal: int) -> dict:
        self.limpiar(sym)   # ordenes sueltas de una posicion anterior impiden preparar la moneda
        self.api.preparar(sym, apal)
        t0 = self.api_ahora()
        orden = self.api.mercado(sym, "BUY" if lado > 0 else "SELL", texto_num(cant, reglas["paso"]))
        p, q, com = self._llenado(sym, orden, t0 - 60_000)
        try:
            s = self.api.poner_stop(sym, "SELL" if lado > 0 else "BUY", texto_num(stop, reglas["tick"]))
        except ErrorBinance as e:   # sin stop no se queda abierta: se cierra en el acto
            self.api.mercado(sym, "SELL" if lado > 0 else "BUY", texto_num(q, reglas["paso"]), reducir=True)
            raise RuntimeError(f"No pude registrar el stop en Binance ({e.msg}); cerré la posición de inmediato") from e
        return {"p_in": p, "cant": q, "comision": com, "ids": {"orden": orden.get("orderId"), "ult": t0, **s}}

    def cerrar(self, op: dict, precio: float, reglas: dict) -> dict:
        self.api.quitar_stops(op["sym"])
        t0 = self.api_ahora()
        orden = self.api.mercado(op["sym"], "SELL" if op["lado"] > 0 else "BUY", texto_num(op["cant"], reglas["paso"]), reducir=True)
        p, _q, com = self._llenado(op["sym"], orden, t0 - 60_000)
        op["ids"]["ult"] = self.api_ahora()
        return {"p_out": p, "comision": com}

    def _en_binance(self, sym: str, posiciones: dict | None) -> float:
        pos = (posiciones or {}).get(sym)
        return abs(float(pos["positionAmt"])) if pos else 0.0

    def revisar(self, op: dict, ahora: int, precio: float, posiciones: dict | None = None, nv: dict | None = None,
                stop_ini: float | None = None) -> list[dict]:
        """Binance manda: lo que queda abierto alli es la verdad. Si queda menos de lo que el bot cree, se cobro una parte o
        se cerro. La etapa se deduce de lo que queda (no del orden de las operaciones), asi un cobro que Binance ejecuta en
        varios pedazos, o dos cobros seguidos, se registran bien. El precio sale de las operaciones de cierre reales."""
        en_binance = self._en_binance(op["sym"], posiciones)
        if en_binance >= op["cant"] - 1e-12:
            return []
        time.sleep(self.espera)   # deja terminar una orden que se este ejecutando en pedazos y vuelve a mirar
        en_binance = self._en_binance(op["sym"], self.api.posiciones())
        if en_binance >= op["cant"] - 1e-12:
            return []
        lado_cierre = "SELL" if op["lado"] > 0 else "BUY"
        desde = int(op["ids"].get("ult") or op["t_in"])
        q_t = pq = com = 0.0
        t_ult = 0
        for t in self.api.operaciones(op["sym"], desde):
            if t["side"] == lado_cierre and int(t["time"]) > desde:
                q_t += float(t["qty"])
                pq += float(t["price"]) * float(t["qty"])
                com += float(t["commission"]) if t.get("commissionAsset") == "USDT" else 0.0
                t_ult = max(t_ult, int(t["time"]))
        cerrado = op["cant"] - en_binance
        # precio medio de lo cerrado: el de las operaciones reales; si Binance no las muestra todas, el resto a precio de marca
        p = (pq + max(0.0, cerrado - q_t) * precio) / max(cerrado, q_t) if q_t else precio
        t = t_ult or ahora
        op["ids"]["ult"] = t
        paso = (nv or {}).get("paso") or 1e-9
        if en_binance <= paso / 2:   # ya no queda nada
            return [{"tipo": "stop" if q_t else "fuera", "p": p, "q": op["cant"], "com": com, "t": t}]
        etapa, cant, fills = op.get("etapa") or 0, op["cant"], []
        if nv:
            ini = op.get("cant_ini") or op["cant"]
            resto1, resto2 = ini - nv["q1"], ini - nv["q1"] - nv["q2"]
            nueva = 2 if en_binance <= resto2 + paso / 2 else 1 if en_binance <= resto1 + paso / 2 else etapa
            if etapa == 0 and nueva >= 1:
                q = max(0.0, cant - max(resto1, en_binance))
                fills.append({"tipo": "tp1", "q": q})
                cant -= q
            if nueva == 2 and etapa <= 1:
                fills.append({"tipo": "tp2", "q": max(0.0, cant - en_binance)})
                cant = en_binance
        if cant - en_binance > 1e-12:   # un pedazo de cobro sin cambiar de etapa
            fills.append({"tipo": "parcial", "q": cant - en_binance})
        return [{**f, "q": round(f["q"], 12), "p": p, "com": com * f["q"] / cerrado, "t": t} for f in fills if f["q"] > 1e-12]

    def financiacion(self, op: dict, ahora: int) -> float:
        desde = (op.get("t_fin") or op["t_in"]) + 1
        return -sum(float(x["income"]) for x in self.api.ingresos(op["sym"], "FUNDING_FEE", desde) if int(x["time"]) <= ahora)

    def asegurar_ordenes(self, op: dict, reglas: dict, nv: dict, stop: float, precio: float) -> list[dict]:
        """Deja en Binance exactamente lo que toca a la etapa: el stop correcto y los cobros pendientes.
        Si el precio ya paso un nivel de cobro, cobra en el acto (a mercado). Si el stop no se puede registrar, cierra todo."""
        sym, lado, tick, paso = op["sym"], op["lado"], reglas["tick"], reglas["paso"]
        lado_cierre = "SELL" if lado > 0 else "BUY"
        etapa = op.get("etapa") or 0
        ordenes = self.api.condicionales(sym)
        fills = []
        # 1) cobros pendientes
        # lo que FALTA cobrar en cada escalon segun lo que de verdad queda (si Binance ya cobro un pedazo, solo el resto)
        ini = op.get("cant_ini") or op["cant"]
        resto1, resto2 = ini - nv["q1"], ini - nv["q1"] - nv["q2"]
        pendientes = []
        if etapa == 0:
            pendientes.append(("tp1", nv["tp1"], self._paso(min(nv["q1"], op["cant"] - resto1), paso)))
        if etapa <= 1:
            ya = pendientes[0][2] if pendientes else 0.0
            pendientes.append(("tp2", nv["tp2"], self._paso(min(nv["q2"], op["cant"] - ya - resto2), paso)))
        pendientes = [x for x in pendientes if x[2] >= reglas.get("min_cant", paso)]
        for tipo, nivel, q in list(pendientes):
            if (lado > 0 and precio >= nivel) or (lado < 0 and precio <= nivel):   # ya paso el nivel: se cobra ahora
                t0 = self.api_ahora()
                orden = self.api.mercado(sym, lado_cierre, texto_num(q, paso), reducir=True)
                p, qq, com = self._llenado(sym, orden, t0 - 60_000)
                fills.append({"tipo": tipo, "p": p, "q": qq, "com": com, "t": self.api_ahora()})
                op["ids"]["ult"] = self.api_ahora()
                return fills   # el bot aplica el cobro (nueva etapa y nuevo stop) y vuelve a llamar
        tps = [o for o in ordenes if o["tipo"] == "TAKE_PROFIT_MARKET"]
        quiero = sorted((round(nivel / tick) * tick, q) for _t, nivel, q in pendientes)
        tengo = sorted((round(o["precio"] / tick) * tick, o["cantidad"]) for o in tps)
        if [(round(a, 10), round(b, 10)) for a, b in quiero] != [(round(a, 10), round(b, 10)) for a, b in tengo]:
            for o in tps:
                self.api.cancelar(sym, o)
            for _t, nivel, q in pendientes:
                self.api.poner_cobro(sym, lado_cierre, texto_num(nivel, tick), texto_num(q, paso))
        # 2) stop de la etapa
        stops = [o for o in ordenes if o["tipo"] == "STOP_MARKET"]
        if len(stops) != 1 or abs(stops[0]["precio"] - stop) > tick / 2:
            for o in stops:
                self.api.cancelar(sym, o)
            try:
                op["ids"].update(self.api.poner_stop(sym, lado_cierre, texto_num(stop, tick)))
            except ErrorBinance as e:   # sin stop no se queda abierta
                self.ultimo_error = f"Binance rechazó el stop de {sym[:-4]} ({e.code}: {e.msg})"
                hay = self._en_binance(sym, self.api.posiciones())
                if hay <= paso / 2:   # Binance ya la cerro: lo registra la proxima revision
                    self.api.quitar_stops(sym)
                    return fills
                t0 = self.api_ahora()
                orden = self.api.mercado(sym, lado_cierre, texto_num(hay, paso), reducir=True)
                p, qq, com = self._llenado(sym, orden, t0 - 60_000)
                self.api.quitar_stops(sym)
                fills.append({"tipo": "stop", "p": p, "q": qq, "com": com, "t": self.api_ahora()})
                op["ids"]["ult"] = self.api_ahora()
        return fills

    @staticmethod
    def _paso(x: float, paso: float) -> float:
        return max(0.0, round(math.floor(x / paso + 1e-6) * paso, 12))

    def limpiar(self, sym: str) -> None:
        """Cancela ordenes condicionales que quedaron sueltas (sin posicion): impiden volver a abrir la moneda."""
        if self._en_binance(sym, self.api.posiciones()) <= 0:
            self.api.quitar_stops(sym)

    def huerfanas(self, del_bot: set[str]) -> dict:
        """Revision general de la cuenta: ordenes sueltas de monedas sin posicion (se cancelan) y posiciones que el bot no
        tiene anotadas (no se tocan, se avisa: podrian ser tuyas)."""
        posiciones = self.api.posiciones()
        canceladas = []
        for sym in sorted(self.api.simbolos_con_ordenes()):
            if sym not in posiciones and sym not in del_bot:
                self.api.quitar_stops(sym)
                canceladas.append(sym)
        return {"canceladas": canceladas, "sin_registro": sorted(s for s in posiciones if s not in del_bot)}

    def api_ahora(self) -> int:
        return int(time.time() * 1000) + self.api.offset
