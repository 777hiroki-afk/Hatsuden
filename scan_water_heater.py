#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
給湯器（風呂）解析用 ECHONET Lite スキャナ（読み取り専用）

LAN 上の ECHONET Lite 機器を探し、給湯器（電気給湯器 0x026B / 瞬間式給湯器 0x0272）が
いれば、読めるプロパティを全部読み出して JSON に保存する。
送るのは Get（読み取り）要求だけで、Set（操作）は一切送らない。

使い方（Windows の PowerShell / コマンドプロンプト）:
    python scan_water_heater.py
    python scan_water_heater.py --subnet 192.168.1.0/24     # 別のネットワークも調べる
    python scan_water_heater.py --all                        # 給湯器以外の機器も全プロパティを読む

標準ライブラリのみ使用（Python 3.8 以上）。
"""
import argparse
import datetime
import ipaddress
import json
import socket
import sys
import time

EL_PORT = 3610
MCAST = "224.0.23.0"
NODE_PROFILE = (0x0E, 0xF0, 0x01)
CONTROLLER = (0x05, 0xFF, 0x01)

ESV_GET = 0x62
ESV_GET_RES = 0x72
ESV_GET_SNA = 0x52
ESV_INF = 0x73

HEATER_CLASSES = {0x026B, 0x0272}

CLASS_NAMES = {
    0x0130: "エアコン",
    0x026B: "電気給湯器（エコキュート等）",
    0x0272: "瞬間式給湯器（ガス給湯器等）",
    0x0273: "浴室暖房乾燥機",
    0x0279: "住宅用太陽光発電",
    0x027B: "床暖房",
    0x027C: "燃料電池",
    0x027D: "蓄電池",
    0x0287: "分電盤メータリング",
    0x0288: "低圧スマート電力量メータ",
    0x0290: "一般照明",
    0x02A5: "マルチ入力PCS",
    0x05FF: "コントローラ",
    0x0EF0: "ノードプロファイル",
}

COMMON_EPC = {
    0x80: "動作状態",
    0x81: "設置場所",
    0x82: "規格Version情報",
    0x83: "識別番号",
    0x88: "異常発生状態",
    0x8A: "メーカコード",
    0x8C: "商品コード",
    0x8D: "製造番号",
    0x97: "現在時刻設定",
    0x98: "現在年月日設定",
    0x9D: "状変アナウンスプロパティマップ",
    0x9E: "Setプロパティマップ",
    0x9F: "Getプロパティマップ",
}

# 電気給湯器（0x026B）で名前が確かなもの。それ以外は生データ（16進）で出す。
HEATER_EPC = {
    0x026B: {
        0xB0: "沸き上げ自動設定",
        0xB2: "沸き上げ中状態",
        0xC3: "給湯中状態",
        0xD1: "給湯温度設定値",
        0xE1: "残湯量計測値",
        0xE2: "タンク容量値",
        0xE3: "風呂自動モード設定（★湯はりの本命）",
        0xE9: "風呂動作状態監視",
    },
    0x0272: {
        0xD0: "給湯器燃焼状態",
        0xD1: "給湯温度設定値",
    },
}


def epc_name(cls, epc):
    if epc in COMMON_EPC:
        return COMMON_EPC[epc]
    return HEATER_EPC.get(cls, {}).get(epc, "")


def class_name(cls):
    return CLASS_NAMES.get(cls, "不明なクラス")


def build_frame(tid, deoj, epcs, esv=ESV_GET):
    b = bytearray([0x10, 0x81, (tid >> 8) & 0xFF, tid & 0xFF])
    b += bytes(CONTROLLER) + bytes(deoj)
    b += bytes([esv, len(epcs)])
    for e in epcs:
        b += bytes([e, 0])
    return bytes(b)


def parse_frame(data):
    if len(data) < 12 or data[0] != 0x10 or data[1] != 0x81:
        return None
    f = {
        "tid": (data[2] << 8) | data[3],
        "seoj": tuple(data[4:7]),
        "deoj": tuple(data[7:10]),
        "esv": data[10],
        "props": [],
    }
    opc = data[11]
    i = 12
    for _ in range(opc):
        if i + 2 > len(data):
            break
        epc, pdc = data[i], data[i + 1]
        f["props"].append((epc, bytes(data[i + 2:i + 2 + pdc])))
        i += 2 + pdc
    return f


def decode_propmap(edt):
    """プロパティマップ（0x9D/0x9E/0x9F）を EPC のリストにする。"""
    if not edt:
        return []
    n = edt[0]
    if n < 16:
        return sorted(edt[1:1 + n])
    epcs = []
    for byte_i, v in enumerate(edt[1:17]):
        for bit in range(8):
            if v & (1 << bit):
                epcs.append(0x80 + byte_i + 0x10 * bit)
    return sorted(epcs)


def decode_instances(edt):
    """0xD6 / 0xD5（インスタンスリスト）を EOJ のリストにする。"""
    if not edt:
        return []
    n = edt[0]
    out = []
    for k in range(n):
        p = 1 + 3 * k
        if p + 3 <= len(edt):
            out.append(tuple(edt[p:p + 3]))
    return out


def eoj_str(eoj):
    return "0x%02X%02X%02X" % eoj


def hexs(b):
    return b.hex().upper() if b else ""


def local_ipv4s():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # 実際には送信しない（経路の確認だけ）
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ip for ip in ips
                  if not ip.startswith("127.") and not ip.startswith("169.254."))


class EchonetClient:
    def __init__(self, local_ips, timeout):
        self.local_ips = local_ips
        self.timeout = timeout
        self.tid = 0
        self.infs = []  # 自発的な通知（INF）も記録しておく
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Windows: 相手がいない IP に送ると recv が ConnectionResetError になるのを抑止
        if hasattr(socket, "SIO_UDP_CONNRESET"):
            try:
                s.ioctl(socket.SIO_UDP_CONNRESET, False)
            except (OSError, ValueError):
                pass
        try:
            s.bind(("", EL_PORT))
            self.port = EL_PORT
        except OSError:
            s.bind(("", 0))
            self.port = s.getsockname()[1]
            print("[注意] UDP 3610 番を使えませんでした（solar_logger.py 等が使用中かも）。"
                  "応答を取りこぼす機器があるかもしれません。"
                  "取りこぼしが疑われる場合は常駐スクリプトを止めてから再実行してください。")
        for ip in local_ips:
            try:
                mreq = socket.inet_aton(MCAST) + socket.inet_aton(ip)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError:
                pass
        s.settimeout(0.2)
        self.sock = s

    def next_tid(self):
        self.tid = (self.tid + 1) & 0xFFFF
        return self.tid

    def _recv(self):
        try:
            data, addr = self.sock.recvfrom(2048)
        except (socket.timeout, ConnectionResetError):
            return None, None
        except OSError:
            return None, None
        f = parse_frame(data)
        if f is None or addr[0] in self.local_ips:
            return None, None
        if f["esv"] == ESV_INF:
            self.infs.append({"ip": addr[0], "seoj": eoj_str(f["seoj"]),
                              "props": {"0x%02X" % e: hexs(d) for e, d in f["props"]}})
        return f, addr[0]

    def discover(self, sweep_targets):
        tid = self.next_tid()
        frame = build_frame(tid, NODE_PROFILE, [0xD6])
        for ip in self.local_ips:
            try:
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                     socket.inet_aton(ip))
                self.sock.sendto(frame, (MCAST, EL_PORT))
            except OSError as e:
                print("  マルチキャスト送信失敗 (%s): %s" % (ip, e))
        nodes = {}
        deadline = time.time() + self.timeout + 1.0
        for k, host in enumerate(sweep_targets):
            try:
                self.sock.sendto(frame, (host, EL_PORT))
            except OSError:
                pass
            if k % 32 == 31:
                self._collect_discovery(tid, nodes, time.time() + 0.05)
        self._collect_discovery(tid, nodes, max(deadline, time.time() + self.timeout))
        return nodes

    def _collect_discovery(self, tid, nodes, until):
        while time.time() < until:
            f, ip = self._recv()
            if f is None:
                continue
            if f["seoj"][:2] != (0x0E, 0xF0):
                continue
            if f["tid"] != tid and f["esv"] != ESV_INF:
                continue
            for epc, edt in f["props"]:
                if epc in (0xD5, 0xD6):
                    nodes[ip] = decode_instances(edt)

    def get(self, ip, deoj, epcs):
        """戻り値: {epc: bytes or None(未対応)}。無応答なら None。"""
        tid = self.next_tid()
        try:
            self.sock.sendto(build_frame(tid, deoj, epcs), (ip, EL_PORT))
        except OSError:
            return None
        until = time.time() + self.timeout
        while time.time() < until:
            f, src = self._recv()
            if f is None or src != ip or f["tid"] != tid:
                continue
            if f["esv"] not in (ESV_GET_RES, ESV_GET_SNA):
                continue
            return {e: (d if d else None) for e, d in f["props"]}
        return None

    def get_each(self, ip, deoj, epcs):
        """1 EPC ずつ読む（まとめ読みを嫌う機器向け）。"""
        out = {}
        for e in epcs:
            r = self.get(ip, deoj, [e])
            out[e] = None if r is None else r.get(e)
        return out


def sweep_list(subnets, local_ips):
    targets = []
    for net in subnets:
        hosts = list(net.hosts()) or [net.network_address]
        for h in hosts:
            s = str(h)
            if s not in local_ips:
                targets.append(s)
    return list(dict.fromkeys(targets))


def main():
    ap = argparse.ArgumentParser(description="給湯器解析用 ECHONET Lite スキャナ（読み取り専用）")
    ap.add_argument("--subnet", action="append", default=[],
                    help="追加でユニキャスト探索するネットワーク（例 192.168.1.0/24）。複数指定可")
    ap.add_argument("--no-sweep", action="store_true",
                    help="マルチキャスト探索だけにする（全アドレスへの個別問い合わせをしない）")
    ap.add_argument("--all", action="store_true",
                    help="給湯器以外の機器も全プロパティを読み出す")
    ap.add_argument("--timeout", type=float, default=2.0, help="1 回の応答待ち秒数（既定 2.0）")
    ap.add_argument("--out", default=None, help="結果 JSON の保存先")
    args = ap.parse_args()

    local_ips = local_ipv4s()
    print("=== 給湯器 ECHONET Lite スキャン（読み取り専用） ===")
    print("このPCのIPアドレス:", ", ".join(local_ips) or "（取得できず）")

    subnets = []
    if not args.no_sweep:
        for ip in local_ips:
            subnets.append(ipaddress.ip_network(ip + "/24", strict=False))
    for s in args.subnet:
        subnets.append(ipaddress.ip_network(s, strict=False))
    subnets = list(dict.fromkeys(subnets))
    targets = sweep_list(subnets, local_ips)
    if subnets:
        print("探索するネットワーク:", ", ".join(str(n) for n in subnets))

    cl = EchonetClient(local_ips, args.timeout)
    print("\n[1/3] 機器を探しています...")
    nodes = cl.discover(targets)
    if not nodes:
        print("  ECHONET Lite 機器が 1 台も見つかりませんでした。")

    report = {
        "scanned_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "local_ips": local_ips,
        "subnets": [str(n) for n in subnets],
        "nodes": [],
    }
    heaters = []

    print("\n[2/3] 各機器の情報を読んでいます...")
    for ip in sorted(nodes, key=lambda x: tuple(int(p) for p in x.split("."))):
        node = {"ip": ip, "profile": {}, "objects": []}
        prof = cl.get(ip, NODE_PROFILE, [0x8A, 0x82, 0x83]) or {}
        node["profile"] = {"0x%02X" % e: hexs(d) for e, d in prof.items()}
        maker = hexs(prof.get(0x8A) or b"")
        print("\n● %s  メーカコード=%s" % (ip, maker or "?"))

        for eoj in nodes[ip]:
            cls = (eoj[0] << 8) | eoj[1]
            obj = {"eoj": eoj_str(eoj), "class": "0x%04X" % cls, "class_name": class_name(cls)}
            basic = cl.get(ip, eoj, [0x9F, 0x9E, 0x9D, 0x80, 0x8A, 0x8C])
            if basic is None or 0x9F not in basic:
                basic = cl.get_each(ip, eoj, [0x9F, 0x9E, 0x9D, 0x80, 0x8A, 0x8C])
            get_map = decode_propmap(basic.get(0x9F) or b"")
            set_map = decode_propmap(basic.get(0x9E) or b"")
            inf_map = decode_propmap(basic.get(0x9D) or b"")
            obj["get_map"] = ["0x%02X" % e for e in get_map]
            obj["set_map"] = ["0x%02X" % e for e in set_map]
            obj["inf_map"] = ["0x%02X" % e for e in inf_map]
            obj["product_code"] = (basic.get(0x8C) or b"").decode("ascii", "replace").strip("\x00 ")

            mark = "★" if cls in HEATER_CLASSES else " "
            print("  %s %s %s  商品コード=%s" % (mark, obj["eoj"], obj["class_name"],
                                            obj["product_code"] or "-"))

            if cls in HEATER_CLASSES or args.all:
                vals = cl.get_each(ip, eoj, get_map)
                obj["values"] = {}
                for e in get_map:
                    v = vals.get(e)
                    obj["values"]["0x%02X" % e] = {
                        "name": epc_name(cls, e),
                        "hex": hexs(v) if v is not None else None,
                        "settable": e in set_map,
                    }
            if cls in HEATER_CLASSES:
                heaters.append((ip, obj, cls, set_map))
            node["objects"].append(obj)
        report["nodes"].append(node)

    report["inf_notifications"] = cl.infs

    print("\n[3/3] 判定")
    if not heaters:
        print("  × 給湯器（0x026B / 0x0272）は見つかりませんでした。")
        print("    → docs/BATH_REMOTE.md の「見つからなかった場合」を確認してください。")
    for ip, obj, cls, set_map in heaters:
        print("\n  ★ 給湯器: %s %s (%s)" % (ip, obj["eoj"], obj["class_name"]))
        print("    Set（操作）できるプロパティ:")
        for e in set_map:
            name = epc_name(cls, e) or "（名前未登録：規格書で要確認）"
            cur = obj.get("values", {}).get("0x%02X" % e, {}).get("hex")
            print("      0x%02X %s  現在値=%s" % (e, name, cur if cur is not None else "-"))
        if cls == 0x026B:
            if 0xE3 in set_map:
                print("    ◎ 風呂自動モード設定(0xE3)が Set 可能です。ECHONET Lite で湯はりを遠隔開始できる見込みです。")
            else:
                print("    △ 0xE3（風呂自動）が Set 不可です。ECHONET Lite からの湯はり開始は難しそうです。")
        else:
            print("    △ 瞬間式給湯器です。上の Set 可能な一覧に風呂関連があるか規格書と照合が必要です。")

    out = args.out or "water_heater_scan_%s.json" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    with open(out, "w", encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False, indent=2)
    print("\n結果を保存しました: %s" % out)
    print("このファイルの中身を Claude に貼ってもらえれば続きを解析します。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
