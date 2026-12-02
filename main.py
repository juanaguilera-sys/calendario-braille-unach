# CALENDARIO BRAILLE FISICO
# Raspberry Pi Pico - MicroPython
# OLED SSD1306 + DS1302 + 4 motores 28BYJ-48 con ULN2003
# + Bluetooth HC-06 (OPCIONAL) por UART0
#
# ANTES DE USAR: gira las cuatro ruedas manualmente hasta el digito 0.
#
# Botones (NUEVOS GPIO):
# SISTEMA (GP28): corto = enciende/apaga.
#                 Apagado + mantener 10 s = CONFIG HORA.
# PANTALLA (GP26): enciende/apaga OLED. En CONFIG: +1 hora.
# DIA (GP27): corto = +1 dia. Largo = -1 dia.
#             En CONFIG: corto +1 minuto, largo -1 minuto.
#
# Bluetooth HC-06 (UART0, 9600): TX Pico = GP16, RX Pico = GP17
# Comandos (terminados en salto de linea):
#   TIME,2026,11,30,14,38,05   SYS,ON / SYS,OFF
#   OLED,ON / OLED,OFF         DAY,+1 / DAY,-1     STATUS

from machine import Pin, I2C, UART
from time import sleep_ms, sleep_us, ticks_ms, ticks_diff
import framebuf

# ---------- CONFIGURACION ----------

MOTOR_PINS = (
    (2, 3, 4, 5),       # Motor 1: decenas del dia
    (6, 7, 8, 9),       # Motor 2: unidades del dia
    (10, 11, 12, 13),   # Motor 3: decenas del mes
    (14, 15, 21, 22)    # Motor 4: unidades del mes
)

POSITIONS = (4, 10, 2, 10)

PASOS_REV = 2048
DELAY_US = 3000
STATE_FILE = "posiciones.txt"

I2C_SDA, I2C_SCL = 0, 1
OLED_ADDR = 0x3C

DS_CLK, DS_DAT, DS_RST = 18, 19, 20

# Botones trasladados para liberar GP16 y GP17
BTN_PANTALLA = 26
BTN_SISTEMA = 28
BTN_DIA = 27

# Bluetooth HC-06 (UART0)
BT_UART_ID = 0
BT_TX = 16          # TX de la Pico -> RXD del HC-06
BT_RX = 17          # RX de la Pico <- TXD del HC-06
BT_BAUD = 9600
UMBRAL_SYNC_S = 2   # solo escribe el RTC si la diferencia supera 2 s

STARTUP_IGNORE_MS = 2000
LARGO_DIA_MS = 1000
LARGO_CONFIG_MS = 10000

# ---------- UTILIDADES ----------

def bcd(v):
    return (v >> 4) * 10 + (v & 0x0F)


def a_bcd(v):
    return ((v // 10) << 4) | (v % 10)


def bcd_valido(v):
    return ((v & 0x0F) <= 9 and ((v >> 4) & 0x0F) <= 9)


def dias_mes(m, y):
    if m == 2:
        return 29 if (y % 4 == 0 and y % 100 != 0) or y % 400 == 0 else 28
    return 30 if m in (4, 6, 9, 11) else 31


def valida(a, mo, d, h, mi, s):
    return (
        2000 <= a <= 2099 and
        1 <= mo <= 12 and
        1 <= d <= dias_mes(mo, a) and
        0 <= h <= 23 and
        0 <= mi <= 59 and
        0 <= s <= 59
    )


def dia_semana(y, m, d):
    t = (0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4)
    if m < 3:
        y -= 1
    return (y + y // 4 - y // 100 + y // 400 + t[m - 1] + d) % 7


def nombre_dia(y, m, d):
    return (
        "Domingo", "Lunes", "Martes", "Miercoles",
        "Jueves", "Viernes", "Sabado"
    )[dia_semana(y, m, d)]


def siguiente_dia(a, mo, d):
    d += 1
    if d > dias_mes(mo, a):
        d = 1
        mo += 1
        if mo > 12:
            mo = 1
            a += 1
            if a > 2099:
                a = 2000
    return a, mo, d


def anterior_dia(a, mo, d):
    d -= 1
    if d < 1:
        mo -= 1
        if mo < 1:
            mo = 12
            a -= 1
            if a < 2000:
                a = 2099
        d = dias_mes(mo, a)
    return a, mo, d


def siguiente_segundo(dt):
    a, mo, d, h, mi, s = dt
    s += 1
    if s > 59:
        s = 0
        mi += 1
        if mi > 59:
            mi = 0
            h += 1
            if h > 23:
                h = 0
                a, mo, d = siguiente_dia(a, mo, d)
    return (a, mo, d, h, mi, s)


def a_segundos(dt):
    """Convierte una fecha/hora en segundos desde 2000-01-01 (para comparar)."""
    a, mo, d, h, mi, s = dt
    dias = 0
    for y in range(2000, a):
        dias += 366 if dias_mes(2, y) == 29 else 365
    for m in range(1, mo):
        dias += dias_mes(m, a)
    dias += d - 1
    return dias * 86400 + h * 3600 + mi * 60 + s


# ---------- DS1302 ----------

class DS1302:

    def __init__(self, clk, dat, rst):
        self.clk = Pin(clk, Pin.OUT)
        self.dat = Pin(dat, Pin.OUT)
        self.rst = Pin(rst, Pin.OUT)

        self.clk.value(0)
        self.rst.value(0)

        self.escribir(7, 0x00)

    def _w(self, b):
        self.dat.init(Pin.OUT)

        for i in range(8):
            self.dat.value((b >> i) & 1)
            sleep_us(2)
            self.clk.value(1)
            sleep_us(2)
            self.clk.value(0)
            sleep_us(2)

    def _r(self):
        self.dat.init(Pin.IN)
        b = 0

        for i in range(8):
            if self.dat.value():
                b |= 1 << i

            self.clk.value(1)
            sleep_us(2)
            self.clk.value(0)
            sleep_us(2)

        return b

    def escribir(self, reg, val):
        self.clk.value(0)
        self.rst.value(1)
        sleep_us(4)

        self._w(0x80 | (reg << 1))
        self._w(val)

        self.rst.value(0)
        self.clk.value(0)
        self.dat.init(Pin.OUT)
        sleep_us(4)

    def leer_reg(self, reg):
        self.clk.value(0)
        self.rst.value(1)
        sleep_us(4)

        self._w(0x81 | (reg << 1))
        v = self._r()

        self.rst.value(0)
        self.clk.value(0)
        self.dat.init(Pin.OUT)
        sleep_us(4)

        return v

    def leer_crudo(self):
        self.clk.value(0)
        self.rst.value(1)
        sleep_us(4)

        self._w(0xBF)

        r = [self._r() for _ in range(7)]

        self.rst.value(0)
        self.clk.value(0)
        self.dat.init(Pin.OUT)
        sleep_us(4)

        return r

    def decodificar(self, r):

        if not bcd_valido(r[0] & 0x7F):
            raise ValueError("BCD segundos")

        if not bcd_valido(r[1] & 0x7F):
            raise ValueError("BCD minutos")

        if not bcd_valido(r[2] & 0x3F):
            raise ValueError("BCD hora")

        if not bcd_valido(r[3] & 0x3F):
            raise ValueError("BCD dia")

        if not bcd_valido(r[4] & 0x1F):
            raise ValueError("BCD mes")

        if not bcd_valido(r[6]):
            raise ValueError("BCD anio")

        dt = (
            2000 + bcd(r[6]),
            bcd(r[4] & 0x1F),
            bcd(r[3] & 0x3F),
            bcd(r[2] & 0x3F),
            bcd(r[1] & 0x7F),
            bcd(r[0] & 0x7F)
        )

        if not valida(*dt):
            raise ValueError("Fecha invalida")

        return dt

    def leer(self):
        r1 = self.leer_crudo()
        sleep_ms(30)
        r2 = self.leer_crudo()

        if r1[0] & 0x80 or r2[0] & 0x80:
            raise ValueError("Reloj detenido CH")

        dt1 = self.decodificar(r1)
        dt2 = self.decodificar(r2)

        if dt1 != dt2 and siguiente_segundo(dt1) != dt2:
            raise ValueError("Lecturas diferentes")

        return dt2

    def programar(self, a, mo, d, h, mi, s):

        self.escribir(7, 0x00)

        self.escribir(0, 0x80)

        self.escribir(6, a_bcd(a - 2000))
        self.escribir(5, a_bcd(dia_semana(a, mo, d) + 1))
        self.escribir(4, a_bcd(mo))
        self.escribir(3, a_bcd(d))
        self.escribir(2, a_bcd(h))
        self.escribir(1, a_bcd(mi))

        self.escribir(0, a_bcd(s))

        self.escribir(7, 0x80)


# ---------- RELOJ Y CONTROL DE ERRORES ----------

class Reloj:

    def __init__(self, rtc):
        self.rtc = rtc
        self.ok = False
        self.fallos = 0

        self.base = (2026, 11, 30, 12, 0, 0)
        self.base_t = ticks_ms()

        self.dias_extra = 0

        self.ultimo_crudo = None

    def leer_seguro(self):
        try:
            dt = self.rtc.leer()
            self.fallos = 0
            self.ok = True
            return dt

        except Exception:
            self.fallos += 1

            if self.fallos >= 3:
                self.ok = False

            return None

    def ahora(self, con_extra=True):

        dt = self.leer_seguro()

        if dt is not None:
            self.base = dt
            self.base_t = ticks_ms()

        a, mo, d, h, mi, s = self.base

        if dt is None:
            t = (
                h * 3600 + mi * 60 + s +
                ticks_diff(ticks_ms(), self.base_t) // 1000
            )

            dias, t = divmod(t, 86400)

            for _ in range(dias):
                a, mo, d = siguiente_dia(a, mo, d)

            h = t // 3600
            mi = (t // 60) % 60
            s = t % 60

        if con_extra:
            for _ in range(abs(self.dias_extra)):
                if self.dias_extra > 0:
                    a, mo, d = siguiente_dia(a, mo, d)
                else:
                    a, mo, d = anterior_dia(a, mo, d)

        return (a, mo, d, h, mi, s)

    def sumar_dia(self):
        self.dias_extra += 1

    def restar_dia(self):
        self.dias_extra -= 1

    def sincronizar(self, dt_tel):
        """Sincroniza el RTC con la hora del telefono (Bluetooth).
        Devuelve True si quedo bien (o no hacia falta escribir),
        False si el RTC no pudo escribirse/verificarse.
        No toca dias_extra (los dias de prueba se conservan)."""

        real = self.ahora(False)

        if abs(a_segundos(dt_tel) - a_segundos(real)) <= UMBRAL_SYNC_S:
            return True

        try:
            self.rtc.programar(*dt_tel)
            sleep_ms(50)
            nuevo = self.rtc.leer()

            if abs(a_segundos(nuevo) - a_segundos(dt_tel)) <= 3:
                self.base = nuevo
                self.base_t = ticks_ms()
                self.ok = True
                self.fallos = 0
                return True

        except Exception:
            pass

        # El RTC fallo: usamos la hora del telefono como respaldo
        self.base = dt_tel
        self.base_t = ticks_ms()
        return False

    def guardar_hora(self, h, mi):

        a, mo, d, _, _, _ = self.ahora()

        self.dias_extra = 0

        self.base = (a, mo, d, h, mi, 0)
        self.base_t = ticks_ms()

        self.ok = False
        self.fallos = 0
        guardado = False

        for intento in range(3):

            try:
                self.rtc.escribir(7, 0x00)

                self.rtc.programar(a, mo, d, h, mi, 0)

                sleep_ms(1100)

                dt1 = self.rtc.leer()

                if dt1[:5] != (a, mo, d, h, mi):
                    continue

                sleep_ms(1100)

                dt2 = self.rtc.leer()

                if dt2 == siguiente_segundo(dt1):
                    guardado = True
                    break

            except Exception:
                pass

        try:
            self.rtc.escribir(7, 0x80)
        except Exception:
            pass

        if guardado:
            self.base = dt2
            self.base_t = ticks_ms()
            self.ok = True
            self.fallos = 0
            return True

        try:
            self.ultimo_crudo = self.rtc.leer_crudo()
        except Exception:
            self.ultimo_crudo = None

        self.ok = False
        self.fallos = 3

        return False


# ---------- BLUETOOTH HC-06 (OPCIONAL) ----------

class BT:
    """UART opcional. Si falla o no hay modulo, el calendario sigue igual.
    El buffer de recepcion (256 bytes) guarda los comandos que lleguen
    mientras los motores se mueven."""

    def __init__(self, ident, tx, rx, baud):
        self.uart = None
        self.buf = bytearray()
        self.ultimo_rx = 0

        try:
            self.uart = UART(
                ident,
                baudrate=baud,
                tx=Pin(tx),
                rx=Pin(rx),
                rxbuf=256
            )
        except Exception:
            self.uart = None

    def poll(self, now):
        """Devuelve la lista de lineas completas recibidas."""
        lineas = []

        if self.uart is None:
            return lineas

        try:
            n = self.uart.any()

            if n:
                datos = self.uart.read(n)

                if datos:
                    self.ultimo_rx = now

                    for b in datos:
                        if b == 10 or b == 13:
                            if self.buf:
                                lineas.append(bytes(self.buf))
                                self.buf = bytearray()
                        elif len(self.buf) < 64:
                            self.buf.append(b)
                        else:
                            self.buf = bytearray()

            elif self.buf and ticks_diff(now, self.ultimo_rx) > 300:
                # Respaldo: si la app no envia salto de linea,
                # se toma el mensaje como completo tras 300 ms de silencio
                lineas.append(bytes(self.buf))
                self.buf = bytearray()

        except Exception:
            self.buf = bytearray()

        return lineas

    def enviar(self, texto):
        if self.uart is None:
            return

        try:
            self.uart.write(texto + "\n")
        except Exception:
            pass


# ---------- MOTORES 28BYJ-48 ----------

SECUENCIA = (
    (1, 1, 0, 0),
    (0, 1, 1, 0),
    (0, 0, 1, 1),
    (1, 0, 0, 1)
)


class Rueda:

    def __init__(self, pins, positions):
        self.pins = [Pin(p, Pin.OUT, value=0) for p in pins]
        self.positions = positions
        self.idx = 0
        self.pos = 0

    def paso(self, sentido):
        self.idx = (self.idx + sentido) % 4

        for p, v in zip(self.pins, SECUENCIA[self.idx]):
            p.value(v)

        self.pos = (self.pos + sentido) % PASOS_REV

    def soltar(self):
        for p in self.pins:
            p.value(0)

    def objetivo(self, digito):
        return (digito * PASOS_REV) // self.positions


def mover_ruedas(ruedas, digitos):

    faltan = []
    sentido = []

    for r, dg in zip(ruedas, digitos):

        delta = (r.objetivo(dg) - r.pos) % PASOS_REV

        if delta > PASOS_REV // 2:
            delta -= PASOS_REV

        faltan.append(abs(delta))
        sentido.append(1 if delta > 0 else -1)

    for _ in range(max(faltan)):

        for i, r in enumerate(ruedas):

            if faltan[i] > 0:
                r.paso(sentido[i])
                faltan[i] -= 1

        sleep_us(DELAY_US)

    for r in ruedas:
        r.soltar()


def digitos_fecha(d, m):
    return (d // 10, d % 10, m // 10, m % 10)


def guardar_estado(ruedas):
    try:
        with open(STATE_FILE, "w") as f:
            f.write(",".join(str(r.pos) for r in ruedas))
    except Exception:
        pass


def cargar_estado(ruedas):
    try:
        with open(STATE_FILE) as f:
            vals = [int(x) for x in f.read().split(",")]

        if len(vals) == len(ruedas):
            for r, v in zip(ruedas, vals):
                r.pos = v % PASOS_REV
                r.idx = r.pos % len(SECUENCIA)

    except Exception:
        pass


# ---------- OLED ----------

def i2c_write(i2c, data):

    for _ in range(5):
        try:
            i2c.writeto(OLED_ADDR, data)
            return True
        except OSError:
            sleep_ms(5)

    return False


INIT = (
    0xAE, 0x20, 0x00, 0x40, 0xA1, 0xC8,
    0x81, 0x7F, 0xA6, 0xA8, 0x3F, 0xD3,
    0x00, 0xD5, 0x80, 0xD9, 0xF1, 0xDA,
    0x12, 0xDB, 0x40, 0x8D, 0x14
)


class OLED:

    def __init__(self, i2c):
        self.i2c = i2c
        self.buf = bytearray(1024)
        self.fb = framebuf.FrameBuffer(
            self.buf, 128, 64, framebuf.MONO_VLSB
        )
        self.iniciar()

    def cmd(self, c):
        i2c_write(self.i2c, bytes((0x00, c)))

    def iniciar(self):
        for c in INIT:
            self.cmd(c)
        self.cmd(0xAF)

    def power(self, on):
        if on:
            self.iniciar()
        else:
            self.cmd(0xAE)

    def show(self):
        for p in range(8):
            i2c_write(
                self.i2c,
                bytes((0x00, 0x21, 0, 127, 0x22, p, p))
            )

            i2c_write(
                self.i2c,
                b'\x40' + bytes(self.buf[p * 128:(p + 1) * 128])
            )

    def mensaje(self, *lineas):
        self.fb.fill(0)
        self.fb.rect(0, 0, 128, 64, 1)

        y = 6

        for t in lineas:
            self.fb.text(t[:14], 4, y, 1)
            y += 14

        self.show()


def texto_grande(fb, s, x, y, k):

    w = len(s) * 8
    tmp = bytearray(w)

    f = framebuf.FrameBuffer(
        tmp, w, 8, framebuf.MONO_VLSB
    )

    f.text(s, 0, 0, 1)

    for cx in range(w):
        for cy in range(8):
            if f.pixel(cx, cy):
                fb.fill_rect(
                    x + cx * k,
                    y + cy * k,
                    k, k, 1
                )


def dibujar(oled, dt, estado):

    a, mo, d, h, mi, s = dt

    fb = oled.fb
    fb.fill(0)

    fb.text(nombre_dia(a, mo, d), 0, 0, 1)
    fb.text(estado[:7], 72, 0, 1)

    g = "%02d/%02d" % (d, mo)

    texto_grande(
        fb, g,
        (128 - len(g) * 24) // 2,
        14, 3
    )

    fb.text(
        "%04d  %02d:%02d:%02d" % (a, h, mi, s),
        0, 54, 1
    )

    oled.show()


def dibujar_config(oled, h, mi):

    fb = oled.fb
    fb.fill(0)
    fb.rect(0, 0, 128, 64, 1)

    fb.text("CONFIG HORA", 4, 4, 1)

    texto_grande(
        fb, "%02d:%02d" % (h, mi),
        14, 18, 3
    )

    fb.text("P:hora D:min", 4, 42, 1)
    fb.text("SIST:guardar", 4, 52, 1)

    oled.show()


# ---------- BOTONES ----------

class Boton:
    """Devuelve True una vez por pulsacion."""

    def __init__(self, pin):
        self.pin = Pin(pin, Pin.IN, Pin.PULL_UP)
        self.armado = False
        self.ultimo = 0

    def pulsado(self, now):

        if self.pin.value() == 1:
            self.armado = True
            return False

        if self.armado and ticks_diff(now, self.ultimo) > 300:
            self.armado = False
            self.ultimo = now
            return True

        return False


class BotonLargo:
    """Corto, largo o cancelacion."""

    def __init__(self, pin, largo_ms):
        self.pin = Pin(pin, Pin.IN, Pin.PULL_UP)
        self.largo_ms = largo_ms
        self.inicio = None
        self.largo = False
        self.suelto = None

    def ms(self, now):
        return (
            ticks_diff(now, self.inicio)
            if self.inicio is not None else 0
        )

    def evento(self, now):

        if self.pin.value() == 0:

            self.suelto = None

            if self.inicio is None:
                self.inicio = now
                self.largo = False

            elif (
                not self.largo and
                ticks_diff(now, self.inicio) >= self.largo_ms
            ):
                self.largo = True
                return "largo"

        elif self.inicio is not None:

            if self.suelto is None:
                self.suelto = now

            elif ticks_diff(now, self.suelto) >= 50:

                held = ticks_diff(self.suelto, self.inicio)
                ev = None

                if not self.largo:

                    if 40 <= held < 2000:
                        ev = "corto"

                    elif held >= 2000:
                        ev = "cancel"

                self.inicio = None
                self.largo = False
                self.suelto = None

                return ev

        return None


# ---------- DIAGNOSTICO RTC EN OLED ----------

def mostrar_error_rtc(oled, reloj):

    if reloj.ultimo_crudo is None:
        oled.mensaje(
            "RTC NO GUARDA",
            "Sin lectura",
            "Revise conexion"
        )
        return

    datos = reloj.ultimo_crudo

    linea1 = " ".join("%02X" % x for x in datos[:4])
    linea2 = " ".join("%02X" % x for x in datos[4:])

    oled.mensaje(
        "RTC NO GUARDA",
        linea1[:14],
        linea2[:14]
    )


# ---------- PROGRAMA PRINCIPAL ----------

def main():

    i2c = I2C(
        0,
        sda=Pin(I2C_SDA),
        scl=Pin(I2C_SCL),
        freq=100000
    )

    oled = OLED(i2c)

    oled.mensaje("Calendario", "Iniciando...")

    rtc = DS1302(DS_CLK, DS_DAT, DS_RST)

    reloj = Reloj(rtc)

    try:
        datos_inicio = rtc.leer_crudo()
        dt_inicio = rtc.decodificar(datos_inicio)

        if valida(*dt_inicio):
            oled.mensaje("RTC OK", "Fecha valida")
        else:
            oled.mensaje("RTC SIN DATOS")

    except Exception:
        oled.mensaje("RTC SIN DATOS")

    sleep_ms(2500)

    ruedas = [
        Rueda(p, n)
        for p, n in zip(MOTOR_PINS, POSITIONS)
    ]

    cargar_estado(ruedas)

    b_pant = Boton(BTN_PANTALLA)
    b_sis = BotonLargo(BTN_SISTEMA, LARGO_CONFIG_MS)
    b_dia = BotonLargo(BTN_DIA, LARGO_DIA_MS)

    # Bluetooth opcional: si falla, bt.uart queda en None y todo sigue igual
    bt = BT(BT_UART_ID, BT_TX, BT_RX, BT_BAUD)

    inicio = ticks_ms()

    modo = "on"
    oled_on = True
    ultima_fecha = None
    ultimo_dibujo = 0
    forzar = True

    cfg_h = cfg_mi = 0
    ultimo_seg = 0

    while True:

        now = ticks_ms()

        p1 = b_pant.pulsado(now)
        ev_sis = b_sis.evento(now)
        ev_dia = b_dia.evento(now)

        if ticks_diff(now, inicio) < STARTUP_IGNORE_MS:
            p1 = False
            ev_sis = ev_dia = None

        # ---------- COMANDOS BLUETOOTH (OPCIONAL) ----------
        # No bloquean ni reemplazan los botones fisicos.

        for crudo in bt.poll(now):

            try:
                partes = crudo.decode().strip().upper().split(",")
                cmd = partes[0]

                if cmd == "TIME" and len(partes) == 7:

                    if modo == "config":
                        bt.enviar("ERROR,BUSY")
                    else:
                        dt_tel = tuple(int(x) for x in partes[1:7])

                        if not valida(*dt_tel):
                            bt.enviar("ERROR,TIME")
                        elif reloj.sincronizar(dt_tel):
                            bt.enviar("OK,TIME")
                        else:
                            bt.enviar("ERROR,RTC")

                elif cmd == "SYS" and len(partes) == 2 and partes[1] in ("ON", "OFF"):

                    if modo == "config":
                        bt.enviar("ERROR,BUSY")
                    else:
                        if partes[1] == "ON" and modo == "off" and ev_sis is None:
                            ev_sis = "corto"
                        elif partes[1] == "OFF" and modo == "on" and ev_sis is None:
                            ev_sis = "corto"

                        bt.enviar("OK,SYS," + partes[1])

                elif cmd == "OLED" and len(partes) == 2 and partes[1] in ("ON", "OFF"):

                    if modo == "config":
                        bt.enviar("ERROR,BUSY")
                    else:
                        nuevo = (partes[1] == "ON")

                        if nuevo != oled_on:
                            oled_on = nuevo

                            if modo == "on":
                                oled.power(oled_on)
                                forzar = True

                        bt.enviar("OK,OLED," + partes[1])

                elif cmd == "DAY" and len(partes) == 2 and partes[1] in ("+1", "1", "-1"):

                    if modo != "on":
                        bt.enviar("ERROR,BUSY")
                    else:
                        if partes[1] == "-1":
                            reloj.restar_dia()
                        else:
                            reloj.sumar_dia()

                        bt.enviar("OK,DAY," + partes[1])

                elif cmd == "STATUS":

                    if modo == "on":
                        est = "ON"
                    elif modo == "config":
                        est = "CONFIG"
                    else:
                        est = "OFF"

                    f = reloj.ahora()

                    bt.enviar(
                        "STATUS,%s,%02d,%02d,%04d" % (est, f[2], f[1], f[0])
                    )

                else:
                    bt.enviar("ERROR,COMMAND")

            except Exception:
                bt.enviar("ERROR,COMMAND")

        # ---------- CONFIGURACION DE HORA ----------

        if modo == "config":

            cambio = False

            if p1:
                cfg_h = (cfg_h + 1) % 24
                cambio = True

            if ev_dia == "corto":
                cfg_mi = (cfg_mi + 1) % 60
                cambio = True

            elif ev_dia == "largo":
                cfg_mi = (cfg_mi - 1) % 60
                cambio = True

            if ev_sis == "corto":

                if reloj.guardar_hora(cfg_h, cfg_mi):

                    oled.mensaje(
                        "Hora guardada",
                        "%02d:%02d:00" % (cfg_h, cfg_mi),
                        "Sistema apagado"
                    )

                else:
                    mostrar_error_rtc(oled, reloj)

                sleep_ms(3000)

                oled.power(False)
                modo = "off"
                ultimo_seg = 0

                continue

            if cambio:
                dibujar_config(oled, cfg_h, cfg_mi)

            sleep_ms(20)
            continue

        # ---------- SISTEMA APAGADO ----------

        if modo == "off":

            if ev_sis == "largo":

                dt = reloj.ahora()

                cfg_h, cfg_mi = dt[3], dt[4]

                oled.power(True)
                dibujar_config(oled, cfg_h, cfg_mi)

                modo = "config"

            elif ev_sis == "corto":

                if oled_on:
                    oled.power(True)

                ultima_fecha = None
                forzar = True
                modo = "on"

            elif ev_sis == "cancel":

                oled.power(False)
                ultimo_seg = 0

            elif b_sis.inicio is not None and not b_sis.largo:

                seg = b_sis.ms(now) // 1000

                if seg >= 2 and seg != ultimo_seg:

                    oled.power(True)
                    oled.mensaje(
                        "Mantenga SIST",
                        "%d / 10 s" % seg
                    )

                    ultimo_seg = seg

            sleep_ms(20)
            continue

        # ---------- SISTEMA ENCENDIDO ----------

        if ev_sis == "corto":

            if oled_on:
                oled.mensaje("Apagando...", "Ruedas a 0")

            mover_ruedas(
                ruedas,
                (0,) * len(ruedas)
            )

            guardar_estado(ruedas)

            oled.power(False)
            modo = "off"
            ultimo_seg = 0

            continue

        if p1:

            oled_on = not oled_on
            oled.power(oled_on)
            forzar = True

        if ev_dia == "corto":
            reloj.sumar_dia()

        elif ev_dia == "largo":
            reloj.restar_dia()

        dt = reloj.ahora()
        fecha = dt[:3]

        if fecha != ultima_fecha:

            if oled_on:
                dibujar(oled, dt, "Mueve")

            mover_ruedas(
                ruedas,
                digitos_fecha(dt[2], dt[1])
            )

            guardar_estado(ruedas)

            ultima_fecha = fecha
            forzar = True

        if (
            oled_on and
            (
                forzar or
                ticks_diff(ticks_ms(), ultimo_dibujo) >= 1000
            )
        ):

            dibujar(
                oled,
                dt,
                "Listo" if reloj.ok else "SinRTC"
            )

            ultimo_dibujo = ticks_ms()
            forzar = False

        sleep_ms(20)


# ---------- CONTROL DE ERRORES ----------

try:
    main()

except Exception as e:

    try:
        i2c = I2C(
            0,
            sda=Pin(I2C_SDA),
            scl=Pin(I2C_SCL),
            freq=100000
        )

        o = OLED(i2c)

        msg = repr(e)

        o.mensaje(
            "FALLO",
            msg[:14],
            msg[14:28]
        )

    except Exception:
        pass
