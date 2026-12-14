# 真车接入说明（RDK X5 + Windows 中控）

本文说明如何把本目录的 Windows 调度中心接到现有 `originbot` ROS 2 工程。
核心原则：**中控不进入机器人 DDS 域**。每台车跑一个 `fleet_agent`，由它主动
通过 WebSocket 连接 Windows 中控；中控只和 agent 说话。

```

┌──────────────────────── Windows 电脑 ────────────────────────┐
│  fleet_center (FastAPI + Web UI)                             │
│  http://192.168.1.10:8000                                    │
│  ws://192.168.1.10:8000/ws/robot/rb01                        │
└───────────────▲──────────────────────────────▲───────────────┘
                │ WebSocket（机器人主动外连）     │
     ┌──────────┴─────────┐          ┌──────────┴─────────┐
     │ rb01 / ROS_DOMAIN=11│          │ rb02 / ROS_DOMAIN=12│
     │ fleet_agent         │          │ fleet_agent         │
     │ route_follower      │          │ route_follower      │
     │ delivery_server     │          │ delivery_server     │
     └─────────────────────┘          └─────────────────────┘
```

每台车设置：

```bash
export ROS_DOMAIN_ID=11          # 每台车唯一
export ROS_LOCALHOST_ONLY=1      # 机器人内部通信，不跨车
```

这样机器人之间不会互相看到 topic/TF，也不会和 Windows 中控组成一个大 DDS 域。
中控也不需要安装 ROS。

---

## 1. 中控下发的协议

### 1.1 任务

```json
{
  "type": "task",
  "task_id": "T-0001",
  "kind": "DELIVERY",
  "phase": "TO_PICKUP",
  "goal": "kitchen",
  "path": {
    "nodes": ["p1", "n2", "n1"],
    "node_s": [0.0, 1.414, 3.414],
    "node_x": [1.0, 2.0, 0.0],
    "node_y": [1.0, 0.0, 0.0],
    "points": [[1.0, 1.0], [1.5, 0.5], [2.0, 0.0], [0.0, 0.0]]
  },
  "permit_index": 2,
  "lease_sec": 10.0
}
```

- `path.nodes` 是中控规划出的节点序列；
- `path.points` 是展开后的折线，可直接给纯跟踪使用；
- `permit_index` 是本次允许到达的最远节点下标；
- `lease_sec` 是通行许可租约。机器人必须在租约过期后停车。

### 1.2 许可延长

```json
{"type": "permit", "task_id": "T-0001", "permit_index": 4, "lease_sec": 10.0}
```

`permit_index` 不前进时，中控仍会按 `lease_sec / 3`（限制在 0.2~5 秒）
周期发送同下标的 permit，用来刷新车端租约。车端每次收到都要把
`lease_until` 重新设为 `now + lease_sec`；不能只在“下标变大”时才续租。

### 1.3 取消 / 接管 / 模式

```json
{"type": "cancel", "task_id": "T-0001", "reason": "operator"}
{"type": "takeover", "reason": "operator"}
{"type": "set_mode", "mode": "FLEET"}
```

`authority` 是车端控制权锁：`released`（默认，允许中控接管/派单）或
`local`（车机 Web 已抢占）。车端上报 `authority=local` 后，中控的
`takeover` 和 `set_mode FLEET` 会被拒绝（HTTP 409 / 车端 AUTHORITY_DENIED），
必须由车机 Web 主动“释放控制权”并上报 `released`，中控才能重新接管。
`SAFE` 是安全状态，不受该锁限制。

### 1.4 机器人上报

```json
{
  "type": "state",
  "state": {
    "robot_id": "rb01",
    "mode": "FLEET",
    "authority": "released",
    "nav_state": "DRIVE",
    "task_id": "T-0001",
    "current_node": "n2",
    "current_edge": ["n2", "n1"],
    "node_source": "TASK",
    "node_distance": 0.02,
    "pose": {"x": 2.0, "y": 0.0, "yaw": 3.14},
    "permit_index": 2,
    "localized": true,
    "lease_valid": true,
    "battery_voltage": 24.1,
    "blocked_sec": 0.0
  }
}
```

```json
{"type": "event", "event": {"robot_id": "rb01", "task_id": "T-0001", "event": "NODE_PASSED", "index": 1}}
{"type": "event", "event": {"robot_id": "rb01", "task_id": "T-0001", "event": "ARRIVED"}}
{"type": "event", "event": {"robot_id": "rb01", "task_id": "T-0001", "event": "BLOCKED", "detail": "obstacle"}}
```

### 1.5 空闲位置上报（人工挪车后恢复位置）

小车空闲（没有车队任务）且已定位时，仍以 5 Hz 上报位置，但节点来源改为
“最近节点”：

```json
{
  "type": "state",
  "state": {
    "robot_id": "rb01",
    "mode": "FLEET",
    "current_node": "n9",
    "node_source": "NEAREST",
    "node_distance": 0.18,
    "pose": {"x": 7.02, "y": 1.03, "yaw": 1.57},
    "localized": true
  }
}
```

- `node_source="NEAREST"` 表示 `current_node` 是车端按位姿投影得到的最近节点；
  中控在 `FLEET` 且无任务时采纳，释放该车旧节点/边占用并登记新节点；
- `current_node=""` 且 `node_source="NEAREST"` 表示车不在任何节点附近
  （超过车端“空闲位置上报距离”，默认 1.0 米）。中控把位置标记为未知，
  保留旧占用但拒绝派单，直到车被挪到节点附近；
- 中控会用车端 `pose` 校验节点坐标：若节点与位姿相距过远，说明两端
  路网文件不一致，会记 `POSITION_MISMATCH` 并拒绝该节点；
- 旧版车端没有 `node_source` 时，中控按 `pose` 自行找最近节点
  （`settings.node_report_max_dist`，默认 1.0 米）作为兼容兜底。

因此人工接管、搬车、重新定位、清除占用之后，不依赖 AMCL 的旧里程计，
只要车端重新定位成功，中控就会按车端上报的节点恢复位置和占用。

事件名：`NODE_PASSED` / `ARRIVED` / `WAITING_PERMIT` / `BLOCKED` / `BLOCKED_CLEARED` /
`FAILED` / `DEVIATED` / `CANCELLED` / `LEASE_LOST`。

---

## 2. 机器人端需要新增的 ROS 接口

> 车端已按本文实现：`originbot_msgs` 增加了 fleet 消息/服务，
> `route_follower` 负责 permit/租约/事件，`fleet_agent` 已作为包内节点
> 随 `delivery_bringup.launch.py` 启动。下面保留协议说明，字段以实际
> `.srv` / `.msg` 文件为准。

### 2.1 `originbot_msgs/srv/ExecuteRoute.srv`

```text
string task_id
string kind                 # DELIVERY / MOVE
string phase                # TO_PICKUP / TO_DROPOFF / MOVE
string goal_station
string graph_version
string[] node_names
float64[] node_x
float64[] node_y
float64[] node_s
float64[] points_x         # 中控展开后的折线，车端直接纯跟踪
float64[] points_y
int32 permit_index
float64 lease_sec
---
bool accepted
string message
```

### 2.2 `originbot_msgs/srv/ExtendPermit.srv`

```text
string task_id
int32 permit_index
float64 lease_sec
---
bool success
string message
```

### 2.3 `originbot_msgs/srv/SetFleetMode.srv`

```text
string mode                 # LOCAL / FLEET / SAFE
string robot_id
string graph_version
string map_yaml
string routes_file
string stations_file
float64 lease_sec
---
bool success
string message
```

### 2.4 `originbot_msgs/msg/FleetRobotState.msg`

```text
string robot_id
string mode
string task_id
string nav_state
string goal_station
string current_node
string[] current_edge
string node_source          # TASK / NEAREST / 空
float32 node_distance       # 位姿到 current_node 的距离（米）
string graph_version
float32 pose_x
float32 pose_y
float32 pose_yaw
float32 progress_s
float32 path_length
int32 node_index
int32 permit_index
bool localized
bool lease_valid
float32 battery_voltage
float32 blocked_sec
builtin_interfaces/Time stamp
```

### 2.5 `originbot_msgs/msg/FleetEvent.msg`

```text
string robot_id
string task_id
string event
string node
string edge
string detail
builtin_interfaces/Time stamp
```

### 2.6 服务端实现位置

三个 service server 放在 `route_follower.py`（permit 必须由真正执行
速度控制的节点持有，才能在边界前停车）：

| 服务 | 类型 | 作用 |
|---|---|---|
| `/delivery/fleet_task` | `ExecuteRoute` | 接收中控任务和已展开折线 |
| `/delivery/fleet_permit` | `ExtendPermit` | 延长 permit / 刷新租约 |
| `/delivery/fleet_mode` | `SetFleetMode` | LOCAL/FLEET/SAFE 切换 |

`route_follower` 还发布：

- `/route/fleet_state`（`FleetRobotState`，5 Hz）
- `/route/fleet_event`（`FleetEvent`）

`delivery_server` 订阅 `/route/fleet_state`，FLEET/SAFE 时拒绝 Web 本地
导航与设定位姿；Web 前端同时锁定“开始导航”和“手动模式”按钮。真正的
手动遥控互锁仍以操作规范为准（rosbridge 本身不限制直接发 `/cmd_vel`）。

---

## 3. 改造 `route_follower.py`

现有 `route_follower` 的职责是“本地规划 + 纯跟踪 + 障碍停车”。接入中控后，
它仍然做纯跟踪和障碍停车，但增加四个能力：

### 3.1 执行中控路径

新增一个服务或内部方法：

```python
def execute_fleet_path(task_id, node_names, node_s, points, permit_index, lease_sec):
    ...
```

- 按 `points` 建 `PolylinePath`；
- 不重新 Dijkstra（路径由中控给）；
- 设置 `self.permit_index`、`self.lease_until`；
- 状态机从 `IDLE -> ROTATE -> DRIVE`。

### 3.2 在 permit 边界停车

在 `DRIVE` 控制循环里，把目标弧长限制为：

```python
target_s = min(path.length, node_s[permit_index])
```

到达 `node_s[permit_index]` 且 `permit_index < len(node_names) - 1` 时：

- 速度置零；
- 状态置 `WAIT_PERMIT`；
- 发布 `FleetEvent(event="WAITING_PERMIT")`；
- 等待 `/delivery/fleet_permit` 或新的 permit。

### 3.3 节点通过事件

纯跟踪经过每个 `node_s[i]` 时发布：

```python
FleetEvent(robot_id=..., task_id=..., event="NODE_PASSED", node=node_names[i])
```

中控收到后释放该节点及之前的边，并延长 permit。

### 3.4 租约看门狗

```python
if time.monotonic() > self.lease_until + 0.5:
    self.stop()                 # 立即零速
    self.state = "SAFE"
    publish FleetEvent(event="LEASE_LOST")
```

中控每 0.5 s tick 一次，并在 permit 不再前进后每 `lease_sec / 3`
（限制在 0.2~5 秒）发送同下标 permit 续租，因此正常长路径不会误报
`LEASE_LOST`。如果网络断开、中控崩溃或调度暂停（暂停时中控停止续租），
机器人最迟在 `lease_sec` 后停车。**这是防止失联后继续行驶的关键。**

> 车端 agent 的本地 `ExtendPermit` 只在“收到新的中控消息之后”才补发一次，
> 作为 ROS 服务偶发漏收的第二道保险；中控周期性 permit 同时充当 agent 的
> “中控还活着”心跳。中控暂停/崩溃后不再有新消息，本地续租会自动停止，
> 否则租约永远不过期，失联必停就会失效。

### 3.5 保留现有障碍停车

现有 `scan ±30° < 0.45 m` 停车逻辑保留，并补发：

- `BLOCKED`（首次停车）
- `BLOCKED_CLEARED`（恢复）

中控在 `blocked_fault_sec`（默认 30 s）后把任务置 FAILED、机器人置 FAULT，
等待人工处理。

---

## 4. `fleet_agent` 部署

`tools/robot_agent_example.py` 是 agent 骨架。真正部署时建议：

1. 复制到机器人工作区，例如
   `originbot_delivery/originbot_delivery/fleet_agent.py`；
2. 安装依赖：`pip3 install websockets`；
3. 用 systemd 或 `delivery_bringup.launch.py` 启动；
4. 设置每台车唯一的 `ROS_DOMAIN_ID` 和 `ROS_LOCALHOST_ONLY=1`；
5. 给 Windows 电脑固定 IP / DHCP 保留，agent 的 `--server` 指向它。

systemd 示例：

```ini
[Unit]
Description=OriginBot Fleet Agent
After=network-online.target

[Service]
Type=simple
User=originbot
Environment=ROS_DOMAIN_ID=11
Environment=ROS_LOCALHOST_ONLY=1
Environment=ROS_DISTRO=humble
ExecStart=/bin/bash -lc "source /opt/tros/humble/setup.bash && \
  source /root/ros2_ws/install/setup.bash && \
  python3 /root/ros2_ws/src/originbot/originbot_delivery/originbot_delivery/fleet_agent.py \
  --robot-id rb01 --server ws://192.168.1.10:8000 --graph-version demo-9x7"
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

`--graph-version` 必须和中控 `/api/health` 返回的 `version` 一致。
默认演示是 `demo-9x7`，生产环境换成地图/路网的哈希。

> 注意：`ROS_DOMAIN_ID` 每台车不同（11、12、13…），不要和 Windows 中控共用。

也可以在机器人 Web 参数页（`http://<RDK_X5_IP>:8080/params.html`
→“车队接入”）中填写 `robot_id`、`ROS_DOMAIN_ID`、中控地址和地图版本。
保存后会生成：

```text
~/.originbot_delivery/config/generated/fleet.json
~/.originbot_delivery/config/generated/fleet.env
```

`delivery_bringup.launch.py` 会在创建 ROS 节点前读取 `fleet.json` 并设置
`ROS_DOMAIN_ID` / `ROS_LOCALHOST_ONLY`；`fleet_agent` 也会自动读取它。
`ROS_DOMAIN_ID` 是启动期变量，修改后必须重启整车服务（页面提供按钮）。

---

## 5. 两种落地阶段

### 阶段 A：先跑起来（改动最小）

如果暂时不想改 `route_follower` 的 permit 逻辑：

- agent 收到 `task` 后，调用现有 `/route/navigate` 或
  `/delivery/navigate_to_station`，让本车按本地 `routes.json` 走；
- 中控的**整条路径原子预约**已经保证不会把冲突路径同时派给两辆车；
- agent 实现租约看门狗：超过 `lease_sec` 没收到中控消息，调用
  `/delivery/cancel_navigation` 并发布零速 `/cmd_vel`；
- 机器人 Web 端在 FLEET 模式下禁止手动导航。

这个阶段能实现“中控派单 + 不碰撞 + 失联停车”，但机器人不会在 permit 边界
停车，属于降级安全。

### 阶段 B：完整 permit（推荐生产）

按第 3 节改造 `route_follower`，机器人严格在 permit 边界停车、按节点上报。
这样即使中控只提前授予前方 2~3 个节点，机器人也绝不会越过授权范围。

---

## 6. 与现有 Web 调试的关系

- 机器人模式为 `LOCAL` 时：本地 Web 端完全可用，调度器不派单；
- 模式为 `FLEET` 时：调度器控制导航，Web 端只保留监视/急停/接管；
- 人工接管：中控发 `takeover`，机器人切 LOCAL 并停车；中控保留最后占用。
  搬车并重新定位后点“清除占用”把控制权交回调度，中控随后以车端上报的
  `current_node` 重新登记位置和占用（见 1.5）。清除后中控先进入
  `WAIT_FLEET`，收到车端 `mode=FLEET` 的状态包才恢复派单；车端切换过程中
  迟到的旧 `LOCAL` 状态包有 5 秒过渡期，不会把中控重新锁回人工驾驶；
- 急停：中控发 cancel 给所有车并切 SAFE；机器人本地急停仍然优先。

---

## 7. 联调顺序

1. Windows 上 `start_demo.bat`，确认布局里的所有模拟车（默认 4 台）能跑完整任务；
2. 单台真车：设置 `ROS_DOMAIN_ID=11`，启动 `fleet_agent`，确认中控显示 ONLINE；
3. 在 Web 端点“人工接管”，确认车切 LOCAL、Web 端可遥控；
4. 点“清除占用”，确认车切回 FLEET；
5. 创建一单近距离任务，观察 `NODE_PASSED`、`permit`、`ARRIVED`；
6. 拔掉网线/关闭中控，确认机器人 `lease_sec` 后停车并报 `LEASE_LOST`；
7. 加第二台车，验证两车路径冲突时后车在待命位等待，前车完成后自动放行；
8. 最后再接入全部 2~12 台车。
