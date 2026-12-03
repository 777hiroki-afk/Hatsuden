#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
エコキュート（電気給湯器 0x026B）の「ふろ自動」を ECHONET Lite で開始する。

  python bath_start.py              # 状態確認だけ（何も操作しない）
  python bath_start.py --yes        # 湯はりを開始する（0xE3 に 0x41 を送る）
  python bath_start.py --stop --yes # ふろ自動を解除する（0xE3 に 0x42 を送る）
  python bath_start.py --ip 192.168.0.20 --yes   # IP を直接指定（探索を省略）

--yes を付けない限り、Set（操作）は送らない。
scan_water_heater.py と同じフォルダに置くこと。
"""
import argparse
import sys
import time

from scan_water_heater import (EL_PORT, EchonetClient, build_frame, decode_propmap,
                               local_ipv4s, parse_frame)

HEATER = (0x02, 0x6B, 0x01)
EPC_BATH_AUTO = 0xE3   # 風呂自動モード設定 0x41=自動入 / 0x42=自動解除
EPC_BATH_STATE = 0xE9  # 風呂動作状態監視
ESV_SETC = 0x61
ESV_SET_RES = 0x71
ESV_SETC_SNA = 0x51

BATH_AUTO = {0x41: "ふろ自動 入", 0x42: "ふろ自動 切"}
BATH_STATE = {0x41: "湯はり中", 0x42: "停止中", 0x43: "保温中"}


def label(table, v):
    if not v:
        return "読めず"
    return "%s (0x%02X)" % (table.get(v[0], "不明"), v[0])


def find_heater(cl):
    nodes = cl.discover([])  # マルチキャストのみ
    for ip, objs in nodes.items():
        for eoj in objs:
            if eoj[:2] == (0x02, 0x6B):
                return ip, eoj
    return None, None


def set_c(cl, ip, eoj, epc, value):
    tid = cl.next_tid()
    frame = bytearray(build_frame(tid, eoj, [], esv=ESV_SETC))
    frame[11] = 1
    frame += bytes([epc, 1, value])
    cl.sock.sendto(bytes(frame), (ip, EL_PORT))
    until = time.time() + cl.timeout
    while time.time() < until:
        f, src = cl._recv()
        if f is None or src != ip or f["tid"] != tid:
            continue
        if f["esv"] == ESV_SET_RES:
            return True
        if f["esv"] == ESV_SETC_SNA:
            return False
    return None


def show(cl, ip, eoj):
    r = cl.get_each(ip, eoj, [EPC_BATH_AUTO, EPC_BATH_STATE, 0xE1])
    print("  ふろ自動設定 :", label(BATH_AUTO, r.get(EPC_BATH_AUTO)))
    print("  風呂の状態   :", label(BATH_STATE, r.get(EPC_BATH_STATE)))
    rest = r.get(0xE1)
    if rest and len(rest) >= 2:
        print("  残湯量       : %d L" % int.from_bytes(rest[:2], "big"))


def main():
    ap = argparse.ArgumentParser(description="エコキュートのふろ自動を ECHONET Lite で操作")
    ap.add_argument("--ip", help="エコキュートの IP（省略時は自動探索）")
    ap.add_argument("--stop", action="store_true", help="ふろ自動を解除する")
    ap.add_argument("--yes", action="store_true", help="実際に操作する（付けないと確認だけ）")
    ap.add_argument("--timeout", type=float, default=2.0)
    args = ap.parse_args()

    cl = EchonetClient(local_ipv4s(), args.timeout)
    if args.ip:
        ip, eoj = args.ip, HEATER
    else:
        ip, eoj = find_heater(cl)
        if not ip:
            print("エコキュートが見つかりません。scan_water_heater.py で場所を確認してください。")
            return 2
    print("エコキュート: %s (0x%02X%02X%02X)" % ((ip,) + eoj))

    smap = cl.get(ip, eoj, [0x9E]) or {}
    if EPC_BATH_AUTO not in decode_propmap(smap.get(0x9E) or b""):
        print("この機器は 0xE3（ふろ自動）を外部から設定できません。")
        return 3

    print("現在の状態:")
    show(cl, ip, eoj)

    value = 0x42 if args.stop else 0x41
    if not args.yes:
        print("\n確認のみで終了しました。実行するには --yes を付けてください。")
        print("※ 実行前に浴槽の栓が閉まっていることを確認してください。")
        return 0

    print("\n%s を送信します..." % BATH_AUTO[value])
    ok = set_c(cl, ip, eoj, EPC_BATH_AUTO, value)
    if ok is None:
        print("応答がありませんでした。")
        return 4
    if not ok:
        print("機器に拒否されました（Set 不可・状態により受付不可など）。")
        return 5
    print("受け付けられました。数秒後の状態:")
    time.sleep(3)
    show(cl, ip, eoj)
    return 0


if __name__ == "__main__":
    sys.exit(main())
