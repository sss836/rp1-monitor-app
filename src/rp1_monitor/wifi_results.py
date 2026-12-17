"""Text shared by the native results pane, history and local report."""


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
            loss = (1 - info["received"] / info["sent"]) * 100
            lines.append(f"{label}{rate} · 丢包 {loss:.1f}% · Ping 返回 {info['received']}/{info['sent']} · "
                         f"平均 {info['avg_ms']} ms · 最大 {info['max_ms']} ms")
    if data.get("error"):
        lines.append(data["error"])
    if data.get("code"):
        lines.append("机器人已恢复" if data.get("restored") else "恢复未确认，请核对现场")
    return "\n".join(lines)
