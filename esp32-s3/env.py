# -*- coding: utf-8 -*-
"""环境传感器：AHT20（温湿度）+ BMP280（气压），共用一条 I2C 总线

接线：VDD 接 3.3V、GND 接 GND、SDA 接 sda、SCL 接 scl。模块一般自带 4.7k~10k
上拉；裸芯片需要在 SDA/SCL 上各加一个上拉到 3.3V。

AHT20（0x38）：触发测量 0xAC 0x33 0x00 → 等 80ms → 读 7 字节，
20 位湿度在前、20 位温度在后，按 2^20 归一：

    湿度 % = raw_h / 2^20 * 100
    温度 °C = raw_t / 2^20 * 200 - 50

BMP280（0x76 或 0x77）：按数据手册的整数补偿算法算气压，先用温度原始值算
t_fine，再代入 dig_P1~P9。输出 Pa，除以 100 得 hPa。温度不用它的——AHT20 更准。

用硬件 I2C（ESP32-S3 的 GPIO 经矩阵映射），100kHz，对 CPU 频率没有要求，
降频期间也能读。一次读取阻塞约 90ms（AHT20 的 80ms 测量 + 总线收发），
须放在主循环里，不要放进 HTTP 请求路径。
"""

import struct
import time
from machine import I2C, Pin

AHT_ADDR = 0x38
BMP_ADDRS = (0x76, 0x77)
POWER_MS = 40        # 上电到可通信，两片都够用
MEASURE_MS = 80      # AHT20 一次测量，手册 75ms，留 5ms 余量
BUSY_RETRY = 4       # AHT20 读完仍忙时补读次数，每次隔 10ms


class AHT(object):
    """AHT20。构造时探测一遍，无应答抛 OSError。"""

    def __init__(self, i2c):
        self.i2c = i2c
        self.addr = AHT_ADDR
        st = self._status()
        if st is None:
            raise OSError("AHT20 无应答")
        if not st & 0x08:                 # 未校准，取一次系数
            try:
                i2c.writeto(self.addr, b"\xbe\x08\x00")
            except OSError:
                raise OSError("AHT20 校准失败")
            time.sleep_ms(10)

    def _status(self):
        try:
            return self.i2c.readfrom(self.addr, 1)[0]
        except OSError:
            return None

    def read(self):
        """返回 (湿度 %, 温度 °C)，失败返回 None。"""
        i2c = self.i2c
        try:
            i2c.writeto(self.addr, b"\xac\x33\x00")
        except OSError:
            return None
        time.sleep_ms(MEASURE_MS)
        d = None
        for _ in range(BUSY_RETRY):
            try:
                d = i2c.readfrom(self.addr, 7)
            except OSError:
                return None
            if not d[0] & 0x80:           # 不忙，帧有效
                break
            time.sleep_ms(10)
        else:
            d = None
        if not d:
            return None
        hum = ((d[1] << 16) | (d[2] << 8) | d[3]) >> 4
        temp = ((d[3] & 0x0F) << 16) | (d[4] << 8) | d[5]
        h = hum * 100.0 / 1048576.0
        t = temp * 200.0 / 1048576.0 - 50.0
        if h < 0 or h > 100 or t < -50 or t > 150:
            return None
        return h, t


class BMP(object):
    """BMP280 气压计（BME280 也能读气压）。构造时找不到就抛 OSError。"""

    def __init__(self, i2c):
        self.i2c = i2c
        self.addr = None
        for a in BMP_ADDRS:
            try:
                if i2c.readfrom_mem(a, 0xD0, 1)[0] in (0x58, 0x60):
                    self.addr = a
                    break
            except OSError:
                pass
        if self.addr is None:
            raise OSError("BMP280 无应答")
        c = i2c.readfrom_mem(self.addr, 0x88, 24)
        # T1 与 P1 是 unsigned short（P1 通常 3 万多，按 signed 读会变负）
        v = struct.unpack("<HhhHhhhhhhhh", c)
        self.t1, self.t2, self.t3 = v[0], v[1], v[2]
        self.p1 = v[3]
        self.p2, self.p3, self.p4 = v[4], v[5], v[6]
        self.p5, self.p6, self.p7 = v[7], v[8], v[9]
        self.p8, self.p9 = v[10], v[11]
        self.t_fine = 0
        # 0xF5：待机 0.5ms、IIR 滤波 x4、不用 SPI；0xF4：温度 x2、气压 x16、正常模式
        i2c.writeto_mem(self.addr, 0xF5, b"\x08")
        i2c.writeto_mem(self.addr, 0xF4, b"\x57")

    def read(self):
        """返回气压 hPa，失败返回 None。"""
        try:
            d = self.i2c.readfrom_mem(self.addr, 0xF7, 6)
        except OSError:
            return None
        adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
        adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
        # 温度补偿只用来算 t_fine，气压公式要用它
        v1 = ((adc_t >> 3) - (self.t1 << 1)) * self.t2 >> 11
        v2 = ((((adc_t >> 4) - self.t1) * ((adc_t >> 4) - self.t1)) >> 12) \
            * self.t3 >> 14
        self.t_fine = v1 + v2
        v1 = self.t_fine - 128000
        v2 = v1 * v1 * self.p6
        v2 += (v1 * self.p5) << 17
        v2 += self.p4 << 35
        v1 = ((v1 * v1 * self.p3) >> 8) + ((v1 * self.p2) << 12)
        v1 = (((1 << 47) + v1) * self.p1) >> 33
        if v1 == 0:
            return None
        p = 1048576 - adc_p
        p = (((p << 31) - v2) * 3125) // v1
        v1 = (self.p9 * (p >> 13) * (p >> 13)) >> 25
        v2 = (self.p8 * p) >> 19
        p = ((p + v1 + v2) >> 8) + (self.p7 << 4)
        if p <= 0:
            return None
        # 手册的输出是 Q24.8 的 Pa（整数部分在高 24 位），除以 256 得 Pa，
        # 再除以 100 得 hPa
        return p / 25600.0


class Env(object):
    """一条总线上的 AHT20 + 可选 BMP280。

    AHT20 是必需的（没有它构造就失败）；BMP280 缺了也能用，气压字段为 None。
    """

    def __init__(self, bus=0, sda=4, scl=5, freq=100000):
        self.i2c = I2C(bus, sda=Pin(sda), scl=Pin(scl), freq=freq)
        time.sleep_ms(POWER_MS)
        self.aht = AHT(self.i2c)
        self.bmp = None
        try:
            self.bmp = BMP(self.i2c)
        except OSError as e:
            print("[env] 气压计不可用:", e)

    def read(self):
        """返回 (温度 °C, 湿度 %, 气压 hPa 或 None)，AHT20 失败返回 None。"""
        v = self.aht.read()
        if not v:
            return None
        h, t = v
        p = None
        if self.bmp:
            try:
                p = self.bmp.read()
            except OSError:
                p = None
        return t, h, p
