"""Text shared by the native results pane, history and local report."""

from .wifi_archive import packet_counts, reply_percent, verdict


def outcome(row):
    result = verdict(row)
    return result + "（有丢包）" if row["status"] == "有丢包" else result


def history_text(row, image):
    saved = row["image"]
    origin = "机器人档案" if row.get("robot_summary") else "本机原件"
    identity = "镜像待核验" if not image else "同一镜像" if image == saved else "其他镜像"
    return (f"{outcome(row)} · {origin} · {row['saved']}\n"
            f"{identity} · {saved['version']} · {saved['uuid']}\n{summary(row)}")


def network_text(row):
    return " · ".join(str(value) for value in (
        row.get("device"), row.get("driver"), row.get("mac"), row.get("state"), row.get("ssid"),
        row.get("bssid"), row.get("ipv4"), f"{row['freq_mhz']} MHz" if row.get("freq_mhz") else "",
        f"信号 {row['signal_pct']}%" if "signal_pct" in row else "",
        "DHCP " + row["dhcp"] if row.get("dhcp") else "") if value)


def inventory_text(data):
    lines = []
    for key, label in (("pc", "电脑"), ("robot", "机器人")):
        lines.extend(f"{label}　{network_text(row)}" for row in data.get(key, []))
    if opts := data.get("settings"):
        lines.append(f"热点 {opts.get('iface')} · 设置信道 {opts.get('channel')} · {opts.get('addr')}")
    return "\n".join(lines)


def summary(data):
    if data.get("robot_summary"):
        from .inspection import describe

        return describe(data)
    lines = []
    if ap := data.get("ap"):
        channel = data.get("channel_setting")
        setting = "自动选频" if channel == "auto" else f"固定 {channel}，未测自动选频"
        lines.append(f"{ap['ssid']} · {ap['bssid']} · {setting} · 实际信道 {ap['channel']} · 启动 {data['start_ms']} ms")
    if peer := data.get("client") or data.get("sta"):
        lines.append(network_text(peer))
        duration = "耗时未取得" if data["dhcp_ms"] is None else f"{data['dhcp_ms']} ms"
        lines.append("DHCP " + duration + (f" · 关联至联网 {data['connect_ms']} ms" if "connect_ms" in data else ""))
    if "sta" in data and not data.get("gateway"):
        lines.append("未取得工位网关 Ping 回应，请核对网络策略")
    for key, label in (("gateway", "工位网关"), ("idle", "空载"), ("up", "电脑 → 机器人"), ("down", "机器人 → 电脑"),
                       ("recovery", "停压后")):
        if info := data.get(key):
            rate = f" {info['mbps']} Mbit/s" if "mbps" in info else ""
            counts = packet_counts(info)
            loss = f"{(1 - counts[1] / counts[0]) * 100:.1f}%" if counts else "未知"
            lines.append(f"{label}{rate} · 回包率 {reply_percent(info)} · 丢包 {loss} · Ping 返回 {info.get('received','—')}/{info.get('sent','—')} · "
                         f"平均 {info.get('avg_ms','—')} ms · 最大 {info.get('max_ms','—')} ms")
    if data.get("error"):
        lines.append(data["error"])
    if data.get("code"):
        lines.append("机器人已恢复" if data.get("restored") else "恢复未确认，请核对现场")
    return "\n".join(lines)
