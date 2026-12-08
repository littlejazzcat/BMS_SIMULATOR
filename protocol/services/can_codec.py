"""编解码器 — 协议无关的 CAN 帧解码"""

import struct
from typing import Optional, Dict, Any, List

from protocol.models.protocol import ProtocolDefinition, MessageDef, FieldDef


class CanCodec:
    """CAN 帧编解码器，构造时注入协议定义"""

    def __init__(self, protocol: ProtocolDefinition):
        self.protocol = protocol
        self._rules = protocol.encoding_rules

    # ── 解码 ──────────────────────────────────────

    def decode(self, msg: MessageDef, data: bytes, field_overrides: Dict = None) -> Dict[str, Any]:
        """解码数据域 → 物理量字典

        field_overrides: {"字段名": {"offset": 新偏移量, "signed": True}}
        覆盖 JSON 的 offset / 启用有符号解码（与 encode 对称）。
        """
        field_overrides = field_overrides or {}
        result = {}
        for field in msg.fields:
            try:
                value = self._unpack_field(field, data, field_overrides.get(field.name))
                result[field.name] = value
            except Exception as e:
                result[field.name] = f"[解码失败: {e}]"
        return result

    def _unpack_hex(self, field: FieldDef, data: bytes) -> str:
        """定长字节串 → 冒号分隔的十六进制（如 MAC 地址）"""
        start = field.byte_start - 1
        chunk = data[start:start + field.length]
        return ":".join(f"{b:02X}" for b in chunk)

    def _decode_sign_magnitude(self, field: FieldDef, raw: int, override: Dict = None) -> float:
        """符号-幅值解码：最高位=方向，低位=偏移量两侧的幅值

        例：offset=400, res=0.1；raw=1000(0x03E8) → 400-100=300A
        """
        sign = (raw >> 15) & 0x01
        mag = raw & 0x7FFF
        offset = override["offset"] if (override and "offset" in override) else (field.offset or 0.0)
        res = field.resolution or 1.0
        phys = mag * res
        return round(offset + phys if sign else offset - phys, 4)

    def _unpack_field(self, field: FieldDef, data: bytes, override: Dict = None) -> Any:
        """根据 data_type 分派解包"""
        if field.data_type == "bits":
            return self._unpack_bits(field, data)
        elif field.data_type == "bcd":
            return self._unpack_bcd(field, data)
        elif field.data_type == "ascii":
            return self._unpack_ascii(field, data)
        elif field.data_type == "float_ieee754":
            return self._unpack_float(field, data)
        elif field.data_type == "int_be":
            return self._unpack_int_be(field, data, override)
        elif field.data_type == "hex":
            return self._unpack_hex(field, data)
        else:  # int_le (default)
            return self._unpack_int_le(field, data, override)

    def _unpack_int_le(self, field: FieldDef, data: bytes, override: Dict = None) -> Any:
        raw = self._read_bytes_le(data, field.byte_start - 1, field.length)
        if field.encoding == "sign_magnitude":
            return self._decode_sign_magnitude(field, raw, override)
        if override and override.get("signed"):
            raw = self._to_signed(raw, field.length)
        if field.enum:
            return {"value": raw, "label": field.enum.get(raw, str(raw))}
        if field.resolution is not None:
            phys = raw * field.resolution
            offset = override["offset"] if (override and "offset" in override) else field.offset
            if offset is not None:
                phys += offset
            return round(phys, 4)
        return raw

    def _unpack_int_be(self, field: FieldDef, data: bytes, override: Dict = None) -> Any:
        raw = self._read_bytes_be(data, field.byte_start - 1, field.length)
        if override and override.get("signed"):
            raw = self._to_signed(raw, field.length)
        if field.enum:
            return {"value": raw, "label": field.enum.get(raw, str(raw))}
        if field.resolution is not None:
            phys = raw * field.resolution
            offset = override["offset"] if (override and "offset" in override) else field.offset
            if offset is not None:
                phys += offset
            return round(phys, 4)
        return raw

    def _unpack_float(self, field: FieldDef, data: bytes) -> Any:
        start = field.byte_start - 1
        chunk = data[start:start + 4]
        if len(chunk) < 4:
            raise ValueError(f"数据不足: 需要4字节浮点, 实际{len(chunk)}字节")
        return round(struct.unpack(">f", chunk)[0], 4)

    def _unpack_bits(self, field: FieldDef, data: bytes) -> Any:
        byte_idx = field.byte_start - 1
        if byte_idx >= len(data):
            raise ValueError(f"字节越界: byte{field.byte_start}, 数据长度{len(data)}")
        byte_val = data[byte_idx]
        mask = ((1 << field.bit_len) - 1) << field.bit_start
        raw = (byte_val & mask) >> field.bit_start
        if field.enum:
            return {"value": raw, "label": field.enum.get(raw, str(raw))}
        return raw

    def _unpack_bcd(self, field: FieldDef, data: bytes) -> Any:
        start = field.byte_start - 1
        chunk = data[start:start + field.length]
        parts = []
        for b in chunk:
            parts.append(f"{b:02X}")
        return " ".join(parts)

    def _unpack_ascii(self, field: FieldDef, data: bytes) -> Any:
        start = field.byte_start - 1
        chunk = data[start:start + field.length]
        return chunk.decode("ascii", errors="replace").strip("\x00").strip()

    # ── 工具方法 ──────────────────────────────────

    @staticmethod
    def _read_bytes_le(data: bytes, offset: int, length: int) -> int:
        """从字节数组读取 Little-Endian 整数"""
        if offset + length > len(data):
            raise ValueError(f"数据不足: offset={offset}, length={length}, 数据长度={len(data)}")
        chunk = data[offset:offset + length]
        return int.from_bytes(chunk, "little")

    @staticmethod
    def _read_bytes_be(data: bytes, offset: int, length: int) -> int:
        """从字节数组读取 Big-Endian 整数"""
        if offset + length > len(data):
            raise ValueError(f"数据不足: offset={offset}, length={length}, 数据长度={len(data)}")
        chunk = data[offset:offset + length]
        return int.from_bytes(chunk, "big")

    @staticmethod
    def _to_signed(raw: int, length: int) -> int:
        """无符号整数 → 有符号（2 的补码解释，与 encode 的 signed 编码对称）"""
        bits = length * 8
        if raw >= (1 << (bits - 1)):
            raw -= (1 << bits)
        return raw

    # ── 编码 ──────────────────────────────────────

    def encode(self, msg: MessageDef, params: Dict[str, Any], field_overrides: Dict = None) -> Dict[str, Any]:
        """编码物理量 → CAN 帧
        params: {"字段名": 物理量值, ...}  或  {"字段名": {"label": "枚举名"}, ...}
        field_overrides: {"字段名": {"offset": 新偏移量, "signed": True}}  覆盖 JSON 的 offset / 启用有符号编码
        返回: {"can_id": int, "can_id_hex": str, "data": bytes, "data_hex": str}
        """
        field_overrides = field_overrides or {}
        data_length = msg.data_length or 8
        data = bytearray(data_length)

        # 自动填充不可编辑字段的默认值
        for field in msg.fields:
            if not field.editable:
                if field.name not in params:
                    if field.default_value is not None:
                        params[field.name] = field.default_value
                    elif field.data_type == "bits" and field.enum:
                        params[field.name] = list(field.enum.keys())[0]
                    else:
                        params[field.name] = 0

        # 先处理整字节字段，再处理 bit 字段（避免覆盖）
        byte_fields = [f for f in msg.fields if f.data_type != "bits"]
        bit_fields = [f for f in msg.fields if f.data_type == "bits"]

        for field in byte_fields:
            if field.name in params:
                ov = field_overrides.get(field.name, {})
                packed = self._pack_field(field, params[field.name], ov.get("offset"), ov.get("signed", False))
                start = field.byte_start - 1
                data[start:start + len(packed)] = packed

        # bit 字段：按字节分组，合并写入
        if bit_fields:
            byte_bit_map: Dict[int, List[FieldDef]] = {}
            for f in bit_fields:
                byte_idx = f.byte_start - 1
                byte_bit_map.setdefault(byte_idx, []).append(f)

            for byte_idx, fields in byte_bit_map.items():
                byte_val = data[byte_idx] if byte_idx < len(data) else 0
                for f in fields:
                    if f.name in params:
                        raw_val = self._resolve_enum_value(f, params[f.name])
                        if isinstance(raw_val, float):
                            raw_val = int(raw_val)
                        mask = ((1 << f.bit_len) - 1) << f.bit_start
                        byte_val = (byte_val & ~mask) | ((raw_val << f.bit_start) & mask)
                if byte_idx < len(data):
                    data[byte_idx] = byte_val

        can_id = self.make_can_id(msg)

        # TP 分包
        if msg.tp and len(data) > 8:
            tp_frames = self.tp_split(msg, bytes(data), can_id)
            return {
                "can_id": can_id,
                "can_id_hex": f"0x{can_id:08X}",
                "data": bytes(data),
                "data_hex": bytes(data).hex(" ").upper(),
                "tp": True,
                "tp_frames": tp_frames,
                "tp_info": f"共 {len(data)} 字节, 分 {len(tp_frames)} 帧 (TP)",
            }

        return {
            "can_id": can_id,
            "can_id_hex": f"0x{can_id:08X}",
            "data": bytes(data),
            "data_hex": bytes(data).hex(" ").upper(),
        }

    def tp_split(self, msg: MessageDef, data: bytes, base_can_id: int) -> list:
        """将长报文按 J1939 TP 分包（标准序号型，对齐实测报文格式）
        返回: [{"frame": N, "can_id": int, "can_id_hex": str, "data": bytes, "data_hex": str, "type": str}, ...]
        """
        frames = []
        total_len = len(data)
        total_packets = (total_len + 6) // 7  # 每帧 7 字节数据，向上取整
        pgn = msg.pgn or 0

        # TP.CM_RTS — 发送方(车辆)→接收方(充电机)
        rts_id = (base_can_id & 0xFF00FFFF) | (0xEC << 16)
        rts = bytearray(8)
        rts[0] = 0x10
        rts[1] = total_len & 0xFF
        rts[2] = (total_len >> 8) & 0xFF
        rts[3] = total_packets & 0xFF
        rts[4] = 0xFF
        rts[5] = pgn & 0xFF; rts[6] = (pgn >> 8) & 0xFF; rts[7] = (pgn >> 16) & 0xFF
        frames.append({"frame": 0, "can_id": rts_id, "can_id_hex": f"0x{rts_id:08X}", "data": bytes(rts), "data_hex": rts.hex(" ").upper(), "type": "TP.CM_RTS"})

        # TP.CM_CTS — 接收方(充电机)→发送方(车辆)，SA/PS 互换
        sa = base_can_id & 0xFF
        ps = (base_can_id >> 8) & 0xFF
        cts_id = (base_can_id & 0xFFFF0000) | (sa << 8) | (ps & 0xFF)
        cts_id = (cts_id & 0xFF00FFFF) | (0xEC << 16)
        cts = bytearray(8)
        cts[0] = 0x11
        cts[1] = total_packets & 0xFF
        cts[2] = 1
        cts[3] = 0xFF; cts[4] = 0xFF
        cts[5] = pgn & 0xFF; cts[6] = (pgn >> 8) & 0xFF; cts[7] = (pgn >> 16) & 0xFF
        frames.append({"frame": 0, "can_id": cts_id, "can_id_hex": f"0x{cts_id:08X}", "data": bytes(cts), "data_hex": cts.hex(" ").upper(), "type": "TP.CM_CTS"})

        # TP.DT — 标准序号型: 首帧 byte0=0x01, 数据从 byte1 起每帧 7 字节, 末帧 0xFF 填充
        dt_id = (base_can_id & 0xFF00FFFF) | (0xEB << 16)
        seq, offset = 1, 0
        while offset < total_len:
            dt = bytearray([0xFF] * 8)
            dt[0] = seq
            n = min(7, total_len - offset)
            dt[1:1 + n] = data[offset:offset + n]
            ttype = "TP.DT 首帧" if seq == 1 else "TP.DT"
            frames.append({"frame": seq, "can_id": dt_id, "can_id_hex": f"0x{dt_id:08X}", "data": bytes(dt), "data_hex": dt.hex(" ").upper(), "type": ttype})
            seq += 1; offset += n
        return frames

    def tp_reassemble(self, frames: list, total_len: int = 0) -> bytes:
        """从 TP.DT 帧序列重组完整数据，兼容两种格式：
        A. 标准 J1939 序号型: 首帧 byte0=0x01, 数据从 byte1 起（总长由 total_len 提供）
        B. 0x10 首帧标记型: 首帧 byte0 高 nibble=0x1, byte1=总长低8位, 数据从 byte2 起
        返回: 重组后的完整数据
        """
        if not frames:
            return b''
        result = bytearray()
        first_frame = None
        first_kind = None
        others = []

        for f in frames:
            if len(f) < 2:
                continue
            if (f[0] & 0xF0) == 0x10:
                # B 型: 0x10 标记首帧
                if first_frame is None:
                    first_frame = f
                    first_kind = 'marker'
            elif f[0] == 0x01 and first_frame is None:
                # A 型: 标准序号 1 首帧
                first_frame = f
                first_kind = 'std'
            else:
                others.append((f[0], f))

        if first_frame is None:
            return b''

        if first_kind == 'marker':
            if not total_len:
                total_len = ((first_frame[0] & 0x0F) << 8) | first_frame[1]
            result.extend(first_frame[2:min(2 + 6, len(first_frame))])
        else:  # std: 首帧序号1, 数据从 byte1 起
            result.extend(first_frame[1:min(8, len(first_frame))])

        others.sort(key=lambda x: x[0])
        for seq, f in others:
            result.extend(f[1:min(8, len(f))])

        if total_len:
            return bytes(result[:total_len])
        return bytes(result)

    def make_can_id(self, msg: MessageDef) -> int:
        """根据 MessageDef 的 can_id_template 构造 CAN ID"""
        t = msg.can_id_template
        # 27930: CAN ID = P(3) << 26 | PF(8) << 16 | PS(8) << 8 | SA(8)
        can_id = 0
        for field_def in self.protocol.can_id_schema.fields:
            name = field_def.name
            if name in t:
                val = t[name]
            elif field_def.fixed_value is not None:
                val = field_def.fixed_value
            else:
                val = 0
            can_id |= (val & ((1 << field_def.bit_len) - 1)) << field_def.bit_start
        return can_id

    def parse_can_id(self, can_id: int) -> dict:
        """从 CAN ID 提取各字段（按 can_id_schema 位域布局）"""
        result = {}
        for field_def in self.protocol.can_id_schema.fields:
            mask = (1 << field_def.bit_len) - 1
            result[field_def.name] = (can_id >> field_def.bit_start) & mask
        return result

    def identify_message(self, can_id: int, data: bytes = None) -> Optional[MessageDef]:
        """从 CAN 帧识别报文类型（按 message_matcher.type 策略）"""
        matcher = self.protocol.message_matcher
        if matcher.type == "pf_based":
            parsed = self.parse_can_id(can_id)
            pf = parsed.get(matcher.match_field or "pf")
            if pf is not None:
                return self.protocol.get_message_by_pf(pf)
        return None

    def _pack_field(self, field: FieldDef, value: Any, offset=None, signed: bool = False) -> bytes:
        """根据 data_type 分派打包"""
        if field.data_type == "int_be":
            return self._pack_int_be(field, value, offset, signed)
        elif field.data_type == "bcd":
            return self._pack_bcd(field, value)
        elif field.data_type == "ascii":
            return self._pack_ascii(field, value)
        elif field.data_type == "float_ieee754":
            return self._pack_float(field, value)
        elif field.data_type == "hex":
            return self._pack_hex(field, value)
        else:  # int_le (default)
            return self._pack_int_le(field, value, offset, signed)

    def _pack_int_le(self, field: FieldDef, value: Any, offset=None, signed: bool = False) -> bytes:
        raw = self._resolve_enum_value(field, value)
        off = offset if offset is not None else field.offset
        if field.encoding == "sign_magnitude":
            return self._encode_sign_magnitude(field, raw, off)
        if field.resolution is not None:
            raw = int(round((raw - (off or 0)) / field.resolution + 1e-9))
        elif isinstance(raw, float):
            raw = int(round(raw))  # 无分辨率的浮点输入 → 整数
        if signed:
            return raw.to_bytes(field.length, "little", signed=True)  # 有符号，负数 2 的补码
        if raw < 0:
            raw = 0  # 负值 clamp 到 0（无符号字节装不下）
        return raw.to_bytes(field.length, "little")

    def _pack_int_be(self, field: FieldDef, value: Any, offset=None, signed: bool = False) -> bytes:
        raw = self._resolve_enum_value(field, value)
        off = offset if offset is not None else field.offset
        if field.resolution is not None:
            raw = int(round((raw - (off or 0)) / field.resolution + 1e-9))
        elif isinstance(raw, float):
            raw = int(round(raw))  # 无分辨率的浮点输入 → 整数
        if signed:
            return raw.to_bytes(field.length, "big", signed=True)
        if raw < 0:
            raw = 0  # 负值 clamp 到 0（无符号字节装不下）
        return raw.to_bytes(field.length, "big")

    def _pack_hex(self, field: FieldDef, value: Any) -> bytes:
        """冒号/空格分隔的十六进制字符串 → 定长字节串"""
        if isinstance(value, str):
            parts = value.replace(":", " ").replace("-", " ").split()
            raw = bytes(int(p, 16) & 0xFF for p in parts)
        elif isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
        else:
            raw = b""
        return raw[:field.length].ljust(field.length, b"\x00")

    def _encode_sign_magnitude(self, field: FieldDef, value: Any, offset) -> bytes:
        """符号-幅值编码：最高位=方向，低位=偏移量两侧的幅值"""
        off = offset if offset is not None else (field.offset or 0.0)
        res = field.resolution or 1.0
        diff = float(value) - off
        sign = 1 if diff >= 0 else 0
        mag = int(round(abs(diff) / res))
        mag = max(0, min(0x7FFF, mag))
        raw = (sign << 15) | mag
        return raw.to_bytes(field.length, "little")

    def _pack_bcd(self, field: FieldDef, value: Any) -> bytes:
        """压缩 BCD 编码

        支持：
        - 十六进制字符串 "13 20 15"（每个空格分隔的片段为 1 字节）
        - 十进制字符串 "25"（按位数填入）
        - 整数 25 → 0x25（单字节）；多字节按低位在前
        """
        if isinstance(value, str):
            s = value.strip()
            if " " not in s and s.isdigit() and len(s) <= field.length * 2:
                s = s.zfill(field.length * 2)
                return bytes(int(s[i:i + 2], 16) for i in range(0, len(s), 2))
            parts = s.split()
            return bytes(int(p, 16) for p in parts)
        if isinstance(value, int):
            out = []
            v = abs(value)
            for _ in range(field.length):
                out.append((((v % 100) // 10) << 4) | (v % 10))
                v //= 100
            return bytes(reversed(out))
        return bytes(value)

    def _pack_ascii(self, field: FieldDef, value: Any) -> bytes:
        text = str(value) if not isinstance(value, str) else value
        result = text.encode("ascii", errors="replace")
        if len(result) < field.length:
            result += b'\x00' * (field.length - len(result))
        return result[:field.length]

    def _pack_float(self, field: FieldDef, value: Any) -> bytes:
        return struct.pack(">f", float(value))

    def _resolve_enum_value(self, field: FieldDef, value: Any):
        """枚举值解析: 支持 dict/str/直接数值。

        注意: float 输入不截断为 int, 保留原值供分辨率转换处理。
        例如 365.1 (物理值) 配合 resolution=0.1 → raw=3651, 而非 int(365.1)=365。
        """
        if isinstance(value, dict):
            return int(value.get("value", 0))
        if isinstance(value, str) and field.enum:
            for k, v in field.enum.items():
                if v == value or str(k) == value:
                    return int(k)
            # 尝试直接解析为数字
            try:
                return int(value)
            except ValueError:
                raise ValueError(f"无法将 '{value}' 映射为枚举值, 可选: {list(field.enum.values())}")
        if isinstance(value, float):
            return value  # 保留浮点, 分辨率转换时处理
        if isinstance(value, int):
            return value
        raise ValueError(f"无法解析字段值: {value}")

    # ── 格式化 ────────────────────────────────────

    def format_decode_result(self, msg: MessageDef, result: Dict[str, Any]) -> List[Dict[str, str]]:
        """将解码结果格式化为表格行"""
        rows = []
        for field in msg.fields:
            value = result.get(field.name, "N/A")
            display_value = value
            unit_str = field.unit or ""

            if isinstance(value, dict) and "label" in value:
                display_value = f"{value['label']} ({value['value']})"
            elif isinstance(value, float):
                display_value = f"{value} {unit_str}".strip()
            elif isinstance(value, int) and field.unit:
                display_value = f"{value} {unit_str}".strip()

            rows.append({
                "字段": field.name,
                "SPN": str(field.spn) if field.spn else "-",
                "字节": f"Byte{field.byte_start}" + (f".{field.bit_start}" if field.bit_start is not None else ""),
                "长度": f"{field.bit_len}bit" if field.bit_len else f"{field.length}B",
                "解码值": str(display_value),
            })
        return rows
