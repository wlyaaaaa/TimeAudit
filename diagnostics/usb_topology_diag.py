"""Read the present Windows device tree and query USB hub ports without changing them."""
import argparse
import ctypes as c
from ctypes import byref, c_ulong, create_unicode_buffer
import json
import re
import struct
from uuid import UUID

HUB_GUID = UUID("f18a0e88-c30c-11d0-8815-00a0c906bed8").bytes_le
BUS_DESCRIPTION = UUID("540b947e-8b40-45bc-a8a2-6a0b894cbda2").bytes_le + struct.pack("<I", 4)
SPEEDS = ["低速 1.5 Mb/s", "全速 12 Mb/s", "高速 480 Mb/s", "超高速 5 Gb/s", "超高速增强 ≥10 Gb/s"]
CRITICAL = re.compile(r"camera|video|audio|display|monitor|lcd|screen|capture|headset|cooler|keyboard|huntsman|存储|摄像|视频|键盘|耳机|音频|屏幕|水冷|显示器", re.I)


def port_info(read, port):
    # usbioctl.h, packed USB_NODE_CONNECTION_INFORMATION_EX and EX_V2.
    index = struct.pack("<I", port)
    info = read(274, index, 4096)
    if len(info) < 35:
        return {"query_error": "端口信息不可读"}
    status = struct.unpack_from("<I", info, 31)[0]
    if status != 1:
        return {"connection_status": status}
    v2 = read(279, struct.pack("<IIII", port, 16, 4, 0), 16)
    flags = v2[12] if len(v2) == 16 else 0
    speed = 4 if flags & 4 else 3 if flags & 1 else info[23]
    limited = bool((flags & 2 and speed < 3) or (flags & 8 and speed < 4))
    result = dict(connection_status=status, speed=SPEEDS[speed] if speed < len(SPEEDS) else None,
                  speed_limited=limited if len(v2) == 16 else None, max_ma=None, self_powered=None)
    # GET_DESCRIPTOR_FROM_NODE_CONNECTION, configuration header only (no SET request).
    if info[22]:
        header = read(260, index + struct.pack("<BBHHH", 0x80, 6, 0x200, 0, 9), 21)
        if len(header) >= 21 and header[13] == 2 and header[17] == info[22]:
            result.update(self_powered=bool(header[19] & 64), max_ma=header[20] * (8 if speed >= 3 else 2))
    return result


def inspect_hub(cm, hub, children):
    path = create_unicode_buffer(4096)
    if cm.CM_Get_Device_Interface_ListW(HUB_GUID, hub, path, len(path), 0) or not path.value:
        return "集线器接口不可读"
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = c.c_void_p
    handle = c.c_void_p(kernel.CreateFileW(path.value, 0, 3, None, 3, 0, None))
    if handle.value == c.c_void_p(-1).value:
        return f"无法读端口，系统错误 {c.get_last_error()}"

    def read(function, data, size):
        buf, count = c.create_string_buffer(data, size), c_ulong()
        if kernel.DeviceIoControl(handle, 0x220000 | (function << 2), buf, size, buf, size, byref(count), None):
            return buf.raw[:count.value]
        return b""

    try:
        # A port in overcurrent or failed enumeration can lack a PnP child.
        descriptor = read(258, bytes(4), 256)
        ports = {n["port"]: n for n in children if n["port"]}
        for port in sorted(ports.keys() | set(range(1, descriptor[6]+1) if len(descriptor) > 6 else ())):
            data = port_info(read, port)
            if port in ports:
                ports[port].update(data)
            elif data.get("connection_status", 0) > 1:
                children.append(dict(name="端口未枚举出设备", kind="port", parent=hub,
                                     port=port, ConfigManagerErrorCode=None, **data))
    finally:
        kernel.CloseHandle(handle)


def enumerate_devices():
    cm = c.WinDLL("cfgmgr32")
    size = c_ulong()
    if cm.CM_Get_Device_ID_List_SizeW(byref(size), None, 0x100):
        raise OSError("读取在用设备数失败")
    ids = create_unicode_buffer(size.value)
    if cm.CM_Get_Device_ID_ListW(None, ids, size, 0x100):
        raise OSError("读取在用设备列表失败")
    nodes = {}
    for key in sorted(ids[:].upper().split("\0")):
        if not key.startswith(("USB\\", "PCI\\")):
            continue
        dev, parent, name = c_ulong(), c_ulong(), create_unicode_buffer(512)
        if cm.CM_Locate_DevNodeW(byref(dev), key, 0):
            continue

        def prop(number):
            buf = create_unicode_buffer(1024)
            length = c_ulong(c.sizeof(buf))
            if not cm.CM_Get_DevNode_Registry_PropertyW(dev, number, None, buf, byref(length), 0):
                return c_ulong.from_buffer(buf).value if number == 29 else buf.value

        service = (prop(5) or "").lower()
        controller = service in {"usbxhci", "usbehci", "usbuhci", "usbohci"}
        if not controller and key.startswith("PCI\\"):
            continue
        if not cm.CM_Get_Parent(byref(parent), dev, 0):
            cm.CM_Get_Device_IDW(parent, name, len(name), 0)
        state, code = c_ulong(), c_ulong()
        error = cm.CM_Get_DevNode_Status(byref(state), byref(code), dev, 0)
        kind = "controller" if controller else "hub" if service.startswith("usbhub") else "device"
        product, dtype = create_unicode_buffer(512), c_ulong()
        cm.CM_Get_DevNode_PropertyW(dev, BUS_DESCRIPTION, byref(dtype), product, byref(c_ulong(c.sizeof(product))), 0)
        title = prop(13) or ("&MI_" not in key and product.value.strip()) or prop(1) or key.split("\\")[1]
        nodes[key] = dict(name=title, kind=kind, parent=name.value.upper(),
                          port=prop(29), ConfigManagerErrorCode=None if error else code.value)
        if controller:
            nodes[key]["location"] = prop(14)
        elif kind == "device":
            nodes[key]["model"] = key.split("\\")[1]
    for key, node in list(nodes.items()):
        if node["kind"] == "hub":
            children = [n for n in nodes.values() if n["parent"] == key]
            problem = inspect_hub(cm, key, children)
            for child in children:
                if child["kind"] == "port":
                    nodes[f"{key}.{child['port']}"] = child
            if problem:
                node["query_error"] = problem
    return nodes


def topology(nodes):
    tree = []
    for key, item in nodes.items():
        parent = nodes.get(item["parent"])
        if item["kind"] == "controller" or parent is None:
            tree.append(item)
        else:
            parent.setdefault("children", []).append(item)
    for index, root in enumerate(tree, 1):
        warnings, candidates = [], []

        def walk(node, path):
            node.pop("parent")
            node["path"] = path
            label = f"{path} {node['name']}"
            if node.get("ConfigManagerErrorCode"):
                warnings.append(f"{label} 设备错误 {node['ConfigManagerErrorCode']}")
            if node.get("connection_status", 1) != 1:
                warnings.append(f"{label} 端口状态异常 {node['connection_status']}")
            if node.get("query_error"):
                warnings.append(f"{label} {node['query_error']}")
            if node.get("speed_limited"):
                warnings.append(f"{label} 速率低于设备能力")
            names = [node["name"]] + [n["name"] for n in node.get("children", []) if node["kind"] == "device"]
            if node["kind"] == "device" and (node.get("speed") in SPEEDS[2:] or CRITICAL.search(" ".join(names))):
                candidates.append(f"{path} " + next((s for s in names if CRITICAL.search(s)), names[0]))
            if node["kind"] == "hub":
                node.get("children", []).sort(key=lambda child: child.get("port") or 0)
            for i, child in enumerate(node.get("children", []), 1):
                if node["kind"] == "device":
                    child["kind"] = "function"
                    child.pop("port", None)
                walk(child, path + "." + str(child.get("port") if node["kind"] == "hub" else i))

        walk(root, str(index))
        if root["kind"] == "controller" and len(candidates) > 1:
            warnings.append("高速或关键外设共用主控，可能争用带宽：" + "、".join(candidates))
        root["warnings"] = warnings
    return tree


def summary(nodes, indent=""):
    for node in nodes:
        details = [node["path"], node["name"]]
        if node.get("location"):
            details.append(node["location"])
        functions = {n["name"] for n in node.get("children", []) if n["kind"] == "function"}
        details.extend(sorted(functions - {node["name"], "USB 输入设备", "USB Input Device", "HID Interface"}))
        if node.get("speed"):
            details.append(node["speed"])
        if node.get("max_ma") is not None:
            details.append(f"声明上限 {node['max_ma']} mA" + ("（自供电）" if node["self_powered"] else ""))
        yield indent + " ".join(details)
        yield from summary([n for n in node.get("children", []) if n["kind"] != "function"], indent + "  ")
        for warning in node.get("warnings", []):
            yield "  提示：" + warning


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="只读查看 USB 主控、端口、速率和供电声明")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    tree = topology(enumerate_devices())
    print(json.dumps(tree, ensure_ascii=False) if args.json else "\n".join(summary(tree)))
