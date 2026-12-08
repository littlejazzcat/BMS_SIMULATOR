"""充电状态机：BMS 侧。

保留 EV 参考实现的状态机骨架，组包统一改用 codec.encode。
状态转换由「收到充电机报文」驱动，周期发送由 PeriodTimer 驱动。
"""

import logging
import queue
import threading
import time

from core.states import ChargingState
from core.modes import ChargingMode, GbMode, AdaptiveMode
from protocol.models.loader import load_protocol
from protocol.services.can_codec import CanCodec as ProtocolCodec
from transport.base import CanFrame
from paths import resource_path

logger = logging.getLogger(__name__)


class ChargingController:
    """BMS 侧充电状态机"""

    # 可选报文（默认周期 0，不发送）
    OPTIONAL_MESSAGES = {"BMV", "BMT", "BSP"}

    # 各报文的默认物理量参数（demo 用）
    DEFAULT_PARAMS = {
        "BHM": {"绝缘监测允许总电压": 750.0},
        "BRM": {
            "车辆通信协议版本号": 0x000101,       # V1.1 → 01 01 00
            "电池类型": "磷酸铁锂",
            "额定容量": 180.0,                    # Ah
            "额定总电压": 750.0,                  # V
            "电池生产厂商名称": "SAIT",           # 4 字节 ascii（SAITER 前 4 字符）
            "生产日期-年": 2025,                  # 物理量年份，编码 = 年份 - 1985
            "生产日期-月": 1,
            "生产日期-日": 1,
            "扩展车辆识别码(EVIN)": "SAITER00000000001",  # 17 字节 ascii
        },
        "BCP": {
            "单体蓄电池最高允许充电电压": 4.2,
            "最高允许充电电流": 180.0,
            "动力蓄电池标称总能量": 135.0,
            "最高允许充电总电压": 750.0,
            "单体蓄电池最高允许温度": 55.0,
            "整车荷电状态SOC": 50.0,
            "车辆接口当前电压测量值": 750.0,
        },
        "BRO_00": {"车辆充电准备好": "未准备好"},
        "BRO_AA": {"车辆充电准备好": "准备好(0xAA)"},
        "BCL": {
            "车辆接口充电电压需求": 400.0,
            "车辆接口充电电流需求": 180.0,
            "充电模式": "恒流充电",
        },
        "BCS": {
            "车辆接口当前电压测量值": 400.0,
            "车辆接口当前电流测量值": 180.0,
            "最高单体蓄电池电压及其组号": (420 << 4) | 1,  # 4.2V + 组号1
            "当前荷电状态SOC": 50.0,
            "估算剩余充电时间": 30.0,
        },
        "BSM": {
            "最高单体蓄电池电压所在编号": 1,
            "当前单体蓄电池最高温度": 30.0,
            "最高动力蓄电池温度检测点编号": 1,
            "当前单体蓄电池最低温度": 25.0,
            "最低动力蓄电池温度检测点编号": 1,
            "单体蓄电池电压过高/过低": "正常",
            "动力蓄电池荷电状态SOC过高/过低": "正常",
            "动力蓄电池充电过电流": "正常",
            "动力蓄电池温度过高": "正常",
            "动力蓄电池绝缘状态": "正常",
            "动力蓄电池组输出连接器连接状态": "正常",
            "充电允许": "允许(恢复)",
        },
        "BST": {"主动中止": "充电机中止"},
        "BSD": {
            "中止荷电状态SOC": 80.0,
            "单体蓄电池最低电压": 3.2,
            "单体蓄电池最高电压": 4.2,
            "动力蓄电池最低温度": 25.0,
            "动力蓄电池最高温度": 30.0,
        },
        "BEM": {"接收CTS/CML超时": "超时"},
    }

    # 超时配置（秒）
    TIMEOUTS = {
        "wait_chm": 30.0,       # 等 CHM
        "wait_crm_00": 30.0,    # 发 BHM 后等 CRM=00
        "wait_crm_aa": 5.0,     # 发 BRM 后等 CRM=AA
        "wait_cml": 5.0,        # 发 BCP 后等 CML
        "wait_cro_aa": 60.0,    # 发 BRO=AA 后等 CRO=AA
    }

    # 等接收方 TP.CTS 的最长时间（秒）；超时则降级为直接连发 DT
    TP_CTS_TIMEOUT = 0.03

    # 参数 key → 报文缩写的映射（BRO 用数据域首字节区分 00/AA）
    _ABBR_MAP = {"BRO_00": "BRO", "BRO_AA": "BRO"}

    def __init__(self, transport, codec, mode: ChargingMode = None,
                 params: dict = None, event_cb=None):
        self.transport = transport
        self.codec = codec
        self.protocol = codec.protocol
        self.mode = mode or GbMode()
        self.event_cb = event_cb

        # BMS 参数（物理量），默认用 DEFAULT_PARAMS，可被 params 覆盖
        self.params = {}
        self.params.update(self.DEFAULT_PARAMS)
        if params:
            for k, v in params.items():
                self.params.setdefault(k, {}).update(v)

        self.current_state = ChargingState.WAITING_CHM
        self.is_charging = False
        self._stop_requested = False
        self._error_msg = ""
        self.auto_start = False  # 空闲态检测到 CHM 自动启动充电

        self._thread = None
        self._lock = threading.Lock()
        self._command_queue = queue.Queue()

        # TP 发送流控：接收方回 CTS（TP.CM, PF=0xEC, byte0=0x11）后按允许包数发 DT
        self._tp_cts = {}                      # pgn -> (允许包数, 起始包号)
        self._tp_cts_event = threading.Event()
        self._tp_lock = threading.Lock()

        # 自适应模式 BFC 人工覆盖（None = 自动）：用于测试偏移量/应答不一致场景
        # offset_byte: CFC 编码值（4~20，实际偏移 = -编码×100 A）；response: 应答信号文字
        self.bfc_override = {"offset_byte": None, "response": None}

        # 预计算各报文 CAN ID
        self._can_ids = {}
        for m in self.protocol.messages:
            self._can_ids[m.abbr] = self.codec.make_can_id(m)

        # 私有协议（CFC/BFC），自适应模式用
        self.private_protocol = None
        self.private_codec = None
        try:
            self.private_protocol = load_protocol(resource_path("protocol/data/adaptive_private.json"))
            self.private_codec = ProtocolCodec(self.private_protocol)
            for m in self.private_protocol.messages:
                self._can_ids[m.abbr] = self.private_codec.make_can_id(m)
        except Exception as e:
            logger.error("加载私有协议失败: %s", e)

        # 发送周期配置（ms），0 = 不发送；从 protocol 初始化默认周期，可选报文默认 0
        self._cycle_ms = {}
        for m in self.protocol.messages:
            if m.direction == "车辆→充电机":
                self._cycle_ms[m.abbr] = 0 if m.abbr in self.OPTIONAL_MESSAGES else m.cycle_ms
        if self.private_protocol:
            for m in self.private_protocol.messages:
                if m.direction == "车辆→充电机":
                    self._cycle_ms[m.abbr] = m.cycle_ms
        self._last_sent = {}

        # 状态进入时间、各报文首次发送时间
        self._state_start = 0.0
        self._first_sent = {}

        # 收到报文的缓冲：can_id -> 最近一次 data
        self._received = {}

    # ── 模式 / 协议切换 ─────────────────────────────

    def apply_mode(self, mode: ChargingMode, params: dict = None) -> bool:
        """切换模式：按模式的协议文件重载定义，并重建参数与周期表"""
        try:
            self.mode = mode
            protocol_file = getattr(mode, "protocol_file", None)
            if protocol_file:
                path = resource_path(f"protocol/data/{protocol_file}")
                self.protocol = load_protocol(path)
                self.codec = ProtocolCodec(self.protocol)
            self._rebuild_tables(mode)
            self._reset_params(mode, params)
            logger.info("模式已切换: %s（协议 %s）", mode.name, protocol_file)
            return True
        except Exception as e:
            logger.error("切换模式失败: %s", e)
            return False

    def _rebuild_tables(self, mode):
        """重建 CAN ID 表与发送周期表"""
        self._can_ids = {m.abbr: self.codec.make_can_id(m) for m in self.protocol.messages}
        if self.private_protocol:
            for m in self.private_protocol.messages:
                self._can_ids[m.abbr] = self.private_codec.make_can_id(m)

        self._cycle_ms = {}
        for m in self.protocol.messages:
            if m.direction == "车辆→充电机":
                self._cycle_ms[m.abbr] = 0 if m.abbr in self.OPTIONAL_MESSAGES else m.cycle_ms
        if self.private_protocol:
            for m in self.private_protocol.messages:
                if m.direction == "车辆→充电机":
                    self._cycle_ms[m.abbr] = m.cycle_ms
        for abbr, cyc in (getattr(mode, "cycle_overrides", None) or {}).items():
            self._cycle_ms[abbr] = cyc
        self._last_sent = {}

    def _reset_params(self, mode, extra: dict = None):
        """按模式重建参数集（JWT 等自定义协议使用自己的字段）"""
        self.params = {}
        mode_params = getattr(mode, "default_params", None)
        if mode_params:
            for k, v in mode_params.items():
                self.params[k] = dict(v) if isinstance(v, dict) else {}
            # 补齐模式未声明、但协议里存在的发送报文，避免取参数时 KeyError
            for m in self.protocol.messages:
                if m.direction == "车辆→充电机" and m.abbr not in self.params:
                    self.params[m.abbr] = {}
        else:
            self.params.update(self.DEFAULT_PARAMS)
        if extra:
            for k, v in extra.items():
                self.params.setdefault(k, {}).update(v)

    # ── 生命周期 ──────────────────────────────────

    def start(self):
        if self.is_charging:
            return
        self.is_charging = True
        self._stop_requested = False
        self.current_state = ChargingState.WAITING_CHM
        self._state_start = time.time()
        self._first_sent = {}
        self._received = {}
        logger.info("启动充电流程，等待 CHM")
        self._emit("state_changed", {"state": self.current_state.value, "is_charging": True})
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        """请求停止（BMS 主动中止，仅充电态生效）"""
        self._stop_requested = True

    def on_frame(self, frame: CanFrame):
        """transport 回调：收到充电机报文"""
        with self._lock:
            self._received[frame.can_id] = frame.data

        # TP.CM 流控帧（PF=0xEC，J1939 传输协议）：接收方回 CTS 后通知发送端放行
        if ((frame.can_id >> 16) & 0xFF) == 0xEC:
            self._handle_tp_cts(frame.data)

        msg = self.codec.identify_message(frame.can_id, frame.data)

        # 自动启动：空闲态检测到 CHM 自动开始充电
        if self.auto_start and not self.is_charging and msg is not None and msg.abbr == "CHM":
            self.start()
            with self._lock:
                self._received[frame.can_id] = frame.data  # start() 清空了 _received，重新记录本帧 CHM
        # CFC 处理（自适应模式）
        is_cfc = bool(self.private_protocol) and frame.can_id == self._can_ids.get("CFC")
        if is_cfc:
            self.mode.on_cfc(self, frame.data)
        # CRM 处理（FAST 模式检查标识）
        elif msg is not None and msg.abbr == "CRM":
            self.mode.on_crm(self, frame.data)

        # 解析数据域（多帧不解析）
        if is_cfc:
            cfc_msg = self.private_protocol.get_message_by_abbr("CFC")
            parsed = self._parse_fields(self.private_codec, cfc_msg, frame.data)
        else:
            parsed = self._parse_fields(self.codec, msg, frame.data)

        self._emit("frame_rx", {
            "can_id": frame.can_id,
            "data_hex": frame.data.hex(" ").upper(),
            "abbr": "CFC" if is_cfc else (msg.abbr if msg else None),
            "ts": frame.timestamp if frame.timestamp > 0 else time.time(),
            "parsed": parsed,
        })

    def submit_command(self, cmd: dict):
        """web 控制指令入口"""
        self._command_queue.put(cmd)

    # ── 状态机主循环 ──────────────────────────────

    def _run(self):
        while self.is_charging:
            try:
                self._drain_commands()
            except Exception as e:
                logger.error("处理控制指令异常: %s", e)
            if self._stop_requested:
                if self.current_state == ChargingState.CHARGING:
                    self._stop_requested = False  # 复位，让 BST/BSD 流程走完
                    self._transition(ChargingState.SENDING_BST)
                else:
                    self.is_charging = False
                    break
            try:
                # 自适应模式：BFC 周期发送
                if isinstance(self.mode, AdaptiveMode) and self._should_send("BFC"):
                    self._send_bfc()
                self._dispatch()
            except Exception as e:
                logger.error("状态机异常: %s", e)
            time.sleep(0.005)  # 5ms 轮询
        self._emit("state_changed", {"state": "已停止", "is_charging": False})

    def _drain_commands(self):
        while True:
            try:
                cmd = self._command_queue.get_nowait()
            except queue.Empty:
                break
            self._handle_command(cmd)

    def _handle_command(self, cmd: dict):
        action = cmd.get("action")
        if action == "update_params":
            for abbr, fields in cmd.get("params", {}).items():
                key = abbr.upper()
                if key == "BFC":
                    # 枪数量 → mode.gun_count
                    if "充电枪数量" in fields:
                        self.mode.gun_count = int(fields["充电枪数量"])
                    # 覆盖项：未提交/空值/「自动」均视为自动
                    off = fields.get("电流偏移量")
                    if off in (None, "", "自动"):
                        self.bfc_override["offset_byte"] = None
                    else:
                        try:
                            v = int(off)
                        except (TypeError, ValueError):
                            v = None
                        # 超出单字节会编码溢出，导致 BFC 无法发送；钳到 0~255 并告警
                        if v is not None and not (0 <= v <= 255):
                            logger.warning(
                                "BFC 电流偏移量 %s 超出编码范围（0~255），已钳位", off)
                            v = max(0, min(255, v))
                        self.bfc_override["offset_byte"] = v
                    resp = fields.get("应答信号")
                    self.bfc_override["response"] = (
                        None if resp in (None, "", "自动") else resp)
                    continue
                # 周期优先处理：BRO 的 params 键是 BRO_00/BRO_AA，不能因参数校验被丢掉
                cycle = fields.get("__cycle_ms__")
                if cycle is not None:
                    self._cycle_ms[key] = int(cycle)
                if key not in self.params:
                    continue
                phys = {k: v for k, v in fields.items() if k != "__cycle_ms__"}
                self.params[key].update(phys)
            self._emit("param_applied", {"params": cmd.get("params", {})})
        elif action == "stop":
            self._stop_requested = True

    def _dispatch(self):
        st = self.current_state
        # 收到充电机错误报文 CEM：中止当前流程，进入错误处理（发 BEM）
        if st not in (ChargingState.ERROR, ChargingState.COMPLETED) and self._got("CEM"):
            self._enter_error("收到充电机错误报文(CEM)")
            return
        if st == ChargingState.WAITING_CHM:
            self._state_waiting_chm()
        elif st == ChargingState.SENDING_BHM:
            self._state_sending_bhm()
        elif st == ChargingState.SENDING_BRM:
            self._state_sending_brm()
        elif st == ChargingState.SENDING_BCP:
            self._state_sending_bcp()
        elif st == ChargingState.SENDING_BRO_00:
            self._state_sending_bro_00()
        elif st == ChargingState.SENDING_BRO_AA:
            self._state_sending_bro_aa()
        elif st == ChargingState.CHARGING:
            self._state_charging()
        elif st == ChargingState.SENDING_BST:
            self._state_sending_bst()
        elif st == ChargingState.SENDING_BSD:
            self._state_sending_bsd()
        elif st == ChargingState.ERROR:
            self._state_error()
        elif st == ChargingState.COMPLETED:
            self.is_charging = False

    # ── 各状态处理 ────────────────────────────────

    def _state_waiting_chm(self):
        if self._got("CHM"):
            self._transition(ChargingState.SENDING_BHM)
            return
        if self._elapsed() > self.TIMEOUTS["wait_chm"]:
            self._enter_error("等待CHM超时")

    def _state_sending_bhm(self):
        if "BHM" not in self._first_sent:
            if self._should_send("BHM"):  # 周期 0 = 不发送
                self._send("BHM", self.params["BHM"])
            self._first_sent["BHM"] = time.time()
            return
        if self._got_first("CRM", 0x00):
            self._transition(ChargingState.SENDING_BRM)
            return
        if self._should_send("BHM"):
            self._send("BHM", self.params["BHM"])
        if time.time() - self._first_sent["BHM"] > self.TIMEOUTS["wait_crm_00"]:
            self._enter_error("等待CRM=00超时")

    def _state_sending_brm(self):
        if "BRM" not in self._first_sent:
            if self._should_send("BRM"):  # 周期 0 = 不发送
                self._send("BRM", self.params["BRM"])
                self._last_sent["BRM"] = time.monotonic()  # 避免下一轮立刻重复发送
            self._first_sent["BRM"] = time.time()
            return
        # 收到 CRM=AA（标准/国标）或 CRM=EE（FAST 大电流确认）→ 停发 BRM，转 BCP
        if self._got_first("CRM", 0xAA) or self._got_first("CRM", 0xEE):
            self._transition(ChargingState.SENDING_BCP)
            return
        if self._should_send("BRM"):  # 按设定周期（250ms）重发 BRM
            self._send("BRM", self.params["BRM"])
        if time.time() - self._first_sent["BRM"] > self.TIMEOUTS["wait_crm_aa"]:
            self._enter_error("等待CRM=AA超时")

    def _state_sending_bcp(self):
        if "BCP" not in self._first_sent:
            if self._should_send("BCP"):  # 周期 0 = 不发送
                self._send("BCP", self.params["BCP"])
                self._last_sent["BCP"] = time.monotonic()  # 避免下一轮立刻重复发送
            self._first_sent["BCP"] = time.time()
            return
        if self._got("CML"):
            self._transition(ChargingState.SENDING_BRO_00)
            return
        # 周期重发：接收方可能因 TP 时序丢包（真实桩实测会丢），只发一次则必然超时
        if self._should_send("BCP"):
            self._send("BCP", self.params["BCP"])
        if time.time() - self._first_sent["BCP"] > self.TIMEOUTS["wait_cml"]:
            self._enter_error("等待CML超时")

    def _state_sending_bro_00(self):
        # 周期 0：不发 BRO=00，直接进入 BRO=AA 阶段
        if self._cycle_ms.get("BRO", 0) <= 0:
            self._transition(ChargingState.SENDING_BRO_AA)
            return
        # 按设定周期发 3 帧 BRO=00 后转 BRO=AA
        count = self._first_sent.get("BRO_00_count", 0)
        if count < 3:
            if self._should_send("BRO"):
                self._send("BRO_00", self.params["BRO_00"])
                self._first_sent["BRO_00_count"] = count + 1
            return
        self._transition(ChargingState.SENDING_BRO_AA)

    def _state_sending_bro_aa(self):
        if "BRO_AA" not in self._first_sent:
            if self._should_send("BRO"):  # 周期 0 = 不发送
                self._send("BRO_AA", self.params["BRO_AA"])
            self._first_sent["BRO_AA"] = time.time()
            return
        if self._got_first("CRO", 0xAA):
            self._transition(ChargingState.CHARGING)
            return
        if self._should_send("BRO"):
            self._send("BRO_AA", self.params["BRO_AA"])
        if time.time() - self._first_sent["BRO_AA"] > self.TIMEOUTS["wait_cro_aa"]:
            self._enter_error("等待CRO=AA超时")

    def _state_charging(self):
        if self._got("CST"):
            self._transition(ChargingState.SENDING_BST)
            return
        if self._should_send("BCL"):
            self._send("BCL", self.params["BCL"])
        if self._should_send("BCS"):
            self._send("BCS", self.params["BCS"])
        if self._should_send("BSM"):
            self._send("BSM", self.params["BSM"])

    def _state_sending_bst(self):
        # 周期 0：不发 BST，直接进入 BSD 阶段
        if self._cycle_ms.get("BST", 0) <= 0:
            self._transition(ChargingState.SENDING_BSD)
            return
        # 按设定周期发 10 帧 BST 后转 BSD
        count = self._first_sent.get("BST_count", 0)
        if count < 10:
            if self._should_send("BST"):
                self._send("BST", self.params["BST"])
                self._first_sent["BST_count"] = count + 1
            return
        self._transition(ChargingState.SENDING_BSD)

    def _state_sending_bsd(self):
        if "BSD" not in self._first_sent:
            if self._should_send("BSD"):  # 周期 0 = 不发送
                self._send("BSD", self.params["BSD"])
            self._first_sent["BSD"] = time.time()
            return
        if self._should_send("BSD"):
            self._send("BSD", self.params["BSD"])
        if time.time() - self._first_sent["BSD"] > 5.0:
            self._transition(ChargingState.COMPLETED)

    def _state_error(self):
        if "BEM" not in self._first_sent:
            if self._should_send("BEM"):  # 周期 0 = 不发送
                self._send("BEM", self.params["BEM"])
            self._first_sent["BEM"] = time.time()
            return
        # 收到 CRM=00 重新握手
        if self._got_first("CRM", 0x00):
            # 清掉错误态期间累积的报文标记：否则缓存里最后一批 CEM 会让下一轮
            # _dispatch 立刻再次进入错误态，表现为「发一帧 BRM 就被打回」。
            # 重连后桩端若仍在发新的 CEM，会正常再次报错。
            with self._lock:
                self._received.clear()
            # 重置各报文首帧时间：否则沿用上一轮的计时，一进握手态就立刻判超时
            self._first_sent.clear()
            self._transition(ChargingState.SENDING_BRM)
            return
        if self._should_send("BEM"):
            self._send("BEM", self.params["BEM"])
        if time.time() - self._first_sent["BEM"] > 30.0:
            self._transition(ChargingState.COMPLETED)

    # ── 辅助 ──────────────────────────────────────

    def _handle_tp_cts(self, data: bytes):
        """处理 TP.CM 的 CTS（Clear To Send）：记录接收方允许发送的包数与起始包号

        TP.CM 数据域：byte0=控制字(0x11), byte1=允许包数, byte2=起始包号,
        byte5~7=PGN（小端）
        """
        if len(data) < 8 or data[0] != 0x11:
            return
        allowed = data[1]
        start = data[2]
        pgn = data[5] | (data[6] << 8) | (data[7] << 16)
        with self._tp_lock:
            self._tp_cts[pgn] = (allowed, start)
        self._tp_cts_event.set()

    def _should_send(self, abbr: str) -> bool:
        """按配置周期判断是否该发送（周期 0 = 不发送）"""
        cycle = self._cycle_ms.get(abbr, 0)
        if cycle <= 0:
            return False
        now = time.monotonic()
        last = self._last_sent.get(abbr, 0.0)
        if now - last >= cycle / 1000.0:
            self._last_sent[abbr] = now
            return True
        return False

    def _got(self, abbr: str) -> bool:
        cid = self._can_ids.get(abbr)
        if cid is None:
            return False
        with self._lock:
            return cid in self._received

    def _got_first(self, abbr: str, first_byte: int) -> bool:
        cid = self._can_ids.get(abbr)
        if cid is None:
            return False
        with self._lock:
            data = self._received.get(cid)
        return bool(data and len(data) > 0 and data[0] == first_byte)

    def _elapsed(self) -> float:
        return time.time() - self._state_start

    def _transition(self, new_state: ChargingState):
        self.current_state = new_state
        self._state_start = time.time()
        logger.info("状态切换 → %s", new_state.value)
        self._emit("state_changed", {"state": new_state.value, "is_charging": self.is_charging})

    def _enter_error(self, msg: str):
        self._error_msg = msg
        logger.error("进入错误状态: %s", msg)
        self._emit("error", {"message": msg})
        # 清掉旧报文标记：避免退出错误态后被残留的 CEM / CRM 立刻打回，形成状态抖动。
        # 桩端重连后若仍发新的 CEM，会正常再次进入错误态。
        with self._lock:
            self._received.clear()
        self._transition(ChargingState.ERROR)

    def _send(self, abbr: str, params: dict):
        """编码并发送一帧（或一组 TP 帧）BMS 报文"""
        msg_abbr = self._ABBR_MAP.get(abbr, abbr)
        msg = self.protocol.get_message_by_abbr(msg_abbr)
        if msg is None:
            logger.error("未找到报文: %s", msg_abbr)
            return

        # 电流字段：前端只填正值，后端按「充电电流为负」取负
        # sign_magnitude 编码自带方向位，物理量即真实值，不做取负
        params = dict(params)
        for f in msg.fields:
            v = params.get(f.name)
            if ("电流" in f.name and isinstance(v, (int, float))
                    and getattr(f, "encoding", None) != "sign_magnitude"):
                params[f.name] = -abs(v)

        # 电流字段 offset 覆盖 + 有符号编码（按模式）
        field_overrides = self._field_overrides(msg)

        r = self.codec.encode(msg, params, field_overrides)

        # BRM 编码后改字节（FAST 填充标识）
        if msg_abbr == "BRM" and msg.tp:
            data = bytearray(r["data"])
            data = self.mode.post_encode_brm(data)
            r["data"] = bytes(data)
            r["data_hex"] = bytes(data).hex(" ").upper()
            r["tp_frames"] = self.codec.tp_split(msg, bytes(data), r["can_id"])

        if r.get("tp") and r.get("tp_frames"):
            # TP 分帧：先发 RTS，等接收方 CTS 后再按允许的包数发 DT（超时则降级为连发）
            tp_frames = [fr for fr in r["tp_frames"] if "CTS" not in fr.get("type", "")]
            if tp_frames:
                rts, dts = tp_frames[0], tp_frames[1:]
                pgn = rts["data"][5] | (rts["data"][6] << 8) | (rts["data"][7] << 16)

                with self._tp_lock:
                    self._tp_cts.pop(pgn, None)
                self._tp_cts_event.clear()

                self._send_tp_frame(msg_abbr, rts)  # RTS

                sent = 0
                while sent < len(dts):
                    if self._tp_cts_event.wait(self.TP_CTS_TIMEOUT):
                        self._tp_cts_event.clear()
                        with self._tp_lock:
                            allowed = self._tp_cts.pop(pgn, (len(dts) - sent, sent + 1))[0]
                    else:
                        # 接收方未回 CTS，降级为连续发送（兼容宽松实现）
                        allowed = len(dts) - sent
                    allowed = max(1, min(allowed, len(dts) - sent))
                    for fr in dts[sent:sent + allowed]:
                        self._send_tp_frame(msg_abbr, fr)
                    sent += allowed
            # 额外 emit 一条「完整报文」，带重组后的数据与字段解析
            parsed_full = self._parse_fields(self.codec, msg, r["data"])
            if parsed_full:
                # 明确标注：这条是重组示意，总线上实际发送的是前面的分帧
                parsed_full = [{"name": "说明", "value": "多帧重组示意，非实际发送帧"}] + parsed_full
            self._emit("frame_tx", {
                "abbr": msg_abbr,
                "can_id": r["can_id"],
                "data_hex": r["data_hex"],
                "tp": True,
                "tp_complete": True,
                "ts": time.time(),
                "parsed": parsed_full,
            })
        else:
            frame = CanFrame(can_id=r["can_id"], data=r["data"], direction="tx")
            self.transport.send(frame)
            self._emit("frame_tx", {
                "abbr": msg_abbr,
                "can_id": r["can_id"],
                "data_hex": r["data_hex"],
                "tp": False,
                "ts": time.time(),
                "parsed": self._parse_fields(self.codec, msg, r["data"]),
            })

    def _send_tp_frame(self, abbr: str, fr: dict):
        """发送一帧 TP 分帧（RTS / DT）并上报"""
        frame = CanFrame(can_id=fr["can_id"], data=fr["data"], direction="tx")
        self.transport.send(frame)
        self._emit("frame_tx", {
            "abbr": abbr,
            "can_id": frame.can_id,
            "data_hex": frame.data.hex(" ").upper(),
            "tp": True,
            "ts": time.time(),
            "parsed": None,  # TP 分片不解析
        })

    def _send_bfc(self):
        """自适应模式：周期发送 BFC 报文"""
        if not self.private_codec:
            return
        mode = self.mode
        # 应答信号：优先用人工覆盖值，否则按 CFC 与枪数量自动判定
        override_resp = self.bfc_override.get("response")
        if override_resp:
            response = override_resp
        elif not mode.cfc_received:
            response = "未收到CFC"
        elif mode.charger_gun_count == mode.gun_count:
            response = "枪数量一致"
        else:
            response = "枪数量不一致"
        # 偏移量：优先用人工覆盖的编码值，否则回传 CFC 的编码值（编码 = -offset / 100）
        override_off = self.bfc_override.get("offset_byte")
        if override_off is not None:
            offset_byte = int(override_off)
        else:
            offset_byte = int(-mode.current_offset / 100)
        bfc_msg = self.private_protocol.get_message_by_abbr("BFC")
        r = self.private_codec.encode(bfc_msg, {
            "电流偏移量": offset_byte,
            "充电枪数量": mode.gun_count,
            "应答信号": response,
        })
        frame = CanFrame(can_id=r["can_id"], data=r["data"], direction="tx")
        self.transport.send(frame)
        self._emit("frame_tx", {
            "abbr": "BFC",
            "can_id": r["can_id"],
            "data_hex": r["data_hex"],
            "tp": False,
            "ts": time.time(),
            "parsed": self._parse_fields(self.private_codec, bfc_msg, r["data"]),
        })

    def _field_overrides(self, msg):
        """按当前模式生成字段 offset/signed 覆盖（编码与解析共用）"""
        overrides = {}
        for f in msg.fields:
            if f.offset is not None:
                offset = self.mode.get_offset(f.name)
                if offset is not None:
                    overrides[f.name] = {"offset": offset, "signed": self.mode.is_signed()}
        return overrides

    def _parse_fields(self, codec, msg, data):
        """解析报文数据域 → [{name, value}]。msg 为空返回 None。

        单帧（≤8字节）与 TP 完整数据（重组后）都可解析，调用方负责传入完整数据。
        解析按当前模式套用相同的 offset / signed 覆盖（与发送编码对称）。
        """
        if msg is None:
            return None
        try:
            result = codec.decode(msg, data, self._field_overrides(msg))
        except Exception:
            return None
        parsed = []
        for f in msg.fields:
            v = result.get(f.name, "N/A")
            if isinstance(v, dict):
                label = v.get("label")
                s = str(label) if label is not None else str(v.get("value"))
            else:
                s = str(v)
            if f.unit and not isinstance(v, dict):
                s = f"{s} {f.unit}"
            parsed.append({"name": f.name, "value": s})
        return parsed

    def _emit(self, event_type: str, data: dict):
        if self.event_cb:
            try:
                self.event_cb(event_type, data)
            except Exception:
                pass
