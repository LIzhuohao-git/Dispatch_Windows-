# OriginBot 车队调度中心（Windows 自研例程）

面向 2~12 台 OriginBot 的轻量级中央调度服务。中控跑在 **Windows** 上，
不依赖 ROS；机器人通过车端 `fleet_agent` 主动连中控。自带客户操作 Web 端、
可配置的模拟小车演示和真车接入骨架。

> 适用场景：餐厅/园区内多台同构小车，共用一张地图、一套站点和路网，
> 由中控统一派单、分配路径、控制通行许可，防止堵死。

---

## 1. 包含什么

| 模块 | 说明 |
|---|---|
| `fleet_center/` | 调度内核：路网、Dijkstra、预约表、permit、任务队列 |
| `fleet_center/server.py` | FastAPI：HTTP API + 机器人/操作端 WebSocket |
| `static/` | 客户操作端：地图、任务、小车、接管、日志、急停 |
| `tools/sim_robot.py` | 模拟小车，无真车也能完整演示 |
| `tools/robot_agent_example.py` | 真车侧 `fleet_agent` 骨架 |
| `config/demo_layout.json` | **可配置演示布局**：格子、厨房/餐桌、待命位、避让点、小车 |
| `tools/build_demo.py` | 把布局文件生成完整路网配置 `config/demo_generated.json` |
| `tools/run_demo.py` | 一键生成配置、启动中控和布局里的所有模拟车 |
| `tools/monitor.py` | 实时监控调度内核、每台车的许可/租约/心跳和异常事件 |
| `config/demo.json` | 旧版固定演示配置（单元测试仍在使用） |
| `ROBOT_INTEGRATION.md` | 真车接入、ROS 服务、`route_follower` 改造 |
| `tests/test_core.py` / `tests/test_demo_builder.py` | 调度内核、布局生成器单元测试 |
| `tests/test_lease_renewal.py` | permit 续租回归测试 |
| `tests/test_alternate_route.py` | 避开占用节点/边的备选路径测试 |
| `tests/test_yield.py` | 空闲车被挡路时自动让行（含全节点让行）的测试 |
| `tests/test_authority.py` | 车端抢占/释放控制权、重连锁、释放过渡的测试 |
| `tools/smoke_test.py` | 启动中控 + 布局里的所有模拟车做端到端测试 |

---

## 2. 5 分钟跑起来（Windows）

### 2.1 环境

- Windows 10/11
- Python 3.10+（安装时勾选 “Add Python to PATH”）
- 首次运行需要联网安装 FastAPI/uvicorn/websockets

### 2.2 一键演示

双击：

```text
start_demo.bat
```

它会：

1. 创建 `.venv` 并安装依赖；
2. 读取 `config/demo_layout.json`，生成 `config/demo_generated.json`；
3. 启动中控（端口 8000）；
4. 为布局里的每台车各启动一个模拟车窗口（默认 4 台 `rb01`~`rb04`）；
5. 打开浏览器 `http://127.0.0.1:8000`。

进入 Web 后点右上角 **“布局配置”**，可以直接增删点位、改格子和参数；
保存后按页面提示重启演示生效。

默认布局是 **9 x 7 个格点（8 x 6 个格子）**，旧演示是 5 x 4 个格点
（4 x 3 个格子），每个方向多一倍、可走区域扩大到 4 倍；厨房、餐桌、
充电位、待命位、避让点、小车数量都在布局文件里配置，不再写死在脚本里。

使用自己的布局或参数：

```bat
start_demo.bat config\my_layout.json
start_demo.bat --port 8001 --speed 2.0
start_demo.bat config\my_layout.json --port 8001 --no-browser
```

> 如果端口被占用，`run_demo.py` 会提示。加 `--reuse-center` 可复用已启动的
> 中控，或换一个 `--port`。

### 2.2.1 真实地图 + 虚拟小车

不要用 `start_demo.bat` 跑真实地图：它会按 `config/demo_layout.json`
重新生成 9x7 演示格子，覆盖已经“更新调度路网”应用的真实地图配置。
真实地图 + 虚拟小车请双击：

```text
start_realmap_demo.bat
```

它等价于：

```bat
.venv\Scripts\python.exe tools\run_demo.py --config config\demo_generated.json
```

流程：

1. 小车 Web 上传真实地图，中控地图面板点 **“更新调度路网”**，配置会
   写回 `config/demo_generated.json`；
2. 在 **“调度角色”** 页给每台虚拟小车分配不同的 `home`（建议选
   `parking` 节点；不要都放在同一个节点，否则会互相占位）；
3. **先关闭旧 `start_demo` 的 Fleet Center 和所有模拟小车窗口**；
4. 运行 `start_realmap_demo.bat`。中控和模拟车都会从同一份真实地图
   配置启动。

如果中控已经用**同一份**真实地图配置在运行，只补启动虚拟车：

```bat
start_realmap_demo.bat --reuse-center
```

复用时会校验节点坐标和小车 home 是否一致；如果提示“不是同一张路网/
同一组小车”，说明旧中控还在用 9x7 格子配置（或旧模拟车窗口还在连），
关掉它们重开即可。小车卡片显示“位置 未知”通常就是两边的节点坐标
对不上，事件日志会出现 `POSITION_MISMATCH`。

先只验证一辆虚拟车：

```bat
start_realmap_demo.bat --ids rb01
```

如果任务一直 `等待路径空闲`，事件日志出现 `YIELD_REQUEST` 后跟着
`YIELD_NO_TARGET`，说明挡路车附近没有能让开的支路（单通道地图）。
这时需要在小车 Web 的路网编辑器里，从主通道节点拉出 1~2 个短支路
节点并设为 `parking`，再把虚拟车的 home 分配过去；仅靠调度算法
无法在物理上无处可停的地图里变出避让空间。

### 2.3 手动启动

先生成配置：

```bat
cd fleet_center
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python tools\build_demo.py
```

再启动中控（必须让 `FLEET_CONFIG` 指向生成的配置）：

```bat
set FLEET_CONFIG=config\demo_generated.json
python run.py
```

另开命令行，按布局里的机器人 ID 启动模拟车：

```bat
.venv\Scripts\activate
python tools\sim_robot.py --id rb01 --config config\demo_generated.json --speed 1.5
python tools\sim_robot.py --id rb02 --config config\demo_generated.json --speed 1.5
```

也可以用 `tools\run_demo.py` 自动完成上面所有步骤：

```bat
python tools\run_demo.py --no-browser
python tools\run_demo.py config\my_layout.json --dry-run
```

浏览器打开 `http://127.0.0.1:8000`。

### 2.4 局域网访问

中控默认监听 `0.0.0.0:8000`。`start.bat` 每次启动都会检查 Windows 防火墙
是否放行 TCP 8000，缺规则时会弹 UAC 自动添加（覆盖所有网络配置文件）。

也可以手动执行：

```bat
.venv\Scripts\python.exe tools\net_setup.py ensure
.venv\Scripts\python.exe tools\net_setup.py check
```

或直接添加防火墙规则：

```bat
netsh advfirewall firewall add rule name="OriginBot FleetCenter TCP 8000" dir=in action=allow protocol=TCP localport=8000 profile=any
```

> 手机热点、临时 Wi-Fi 常被 Windows 归类为“公用网络”。如果规则只覆盖
> “专用网络”，表现就是本机浏览器能打开 8000，但机器人/平板连接超时，
> 所以必须加 `profile=any`。

现场可直接双击 `allow_8000.bat` 添加规则（弹 UAC，不需要重启已在运行的服务）；
双击 `check_8000.bat` 会打印本机 IPv4、8000 监听状态、防火墙规则状态，
以及从机器人侧验证的命令。

然后用 `http://<Windows电脑IP>:8000` 打开。建议给 Windows 电脑设置固定 IP
或 DHCP 保留，机器人 `fleet_agent --server ws://<IP>:8000` 指向它。
注意车端填的是 `ws://`（WebSocket），不是 `http://`。

---

## 3. 客户操作说明

![客户操作端](docs/ui.png)

> 截图场景：`rb01` 正在把「厨房」的餐送到「餐桌1」，蓝色虚线为任务路径，
> 红色为已预约路段，橙色圈为当前 permit 边界。

### 3.1 创建配送任务

右侧“创建配送任务”：

1. 选择取餐点（如“厨房”）；
2. 选择送达点（如“餐桌1”）；
3. 选择优先级；
4. 点“创建任务”。

中控自动选空闲小车，先到取餐点，装载后送到送达点，最后自动回待命位。
演示配置开启了 `fair_assignment`，并把 `fairness_tolerance` 设为 1：
派单次数只差一趟时优先选最近的，差两趟以上才强制轮转；关掉后则总是选
离取餐点最近的车。

### 3.2 任务状态

| 状态 | 含义 |
|---|---|
| 等待分配 | 暂时没有可用小车/路径，排队中 |
| 已派单 | 小车正在前往取餐点 |
| 装载中 | 已到取餐点，等待“确认装载”或自动计时 |
| 配送中 | 正在前往送达点 |
| 等待路径 | 已装载，但前方路径被占，在取餐点等待 |
| 回位中 | 任务完成，自动返回待命位 |
| 已完成 / 失败 / 已取消 | 终态 |

`auto_load_sec` 默认 6 秒自动确认装载；设为 `0` 则必须人工点“确认装载”。

### 3.3 小车卡片

- **调度控制**：中控可派单；
- **人工驾驶**：已接管，中控不派单；
- **安全停止 / 故障 / 离线**：不参与派单；
- **抢占控制权（人工接管）**：让小车切 LOCAL，中控保留最后占用；
  若车端 Web 已“抢占控制权”（`authority=local`），该按钮会禁用并返回 409，
  必须先在车机 Web 点“释放控制权”；
- **清除占用**：释放该车占用的节点/边，并把控制权交回调度；车端随后
  按实时位姿上报最近节点，中控自动重新登记位置和占用；车端本地锁定时同样
  会被拒绝，需先在车端释放；
- **模拟阻塞**：仅模拟车使用，演示阻塞告警。

人工搬车（抬起放下，不产生里程计）后的标准流程：中控“人工接管” →
搬车 → 车端 Web 重新设初始位姿并确认车标 → 中控“清除占用” → 车端切回
FLEET 后上报最近节点。若车不在节点附近（超过车端“空闲位置上报距离”），
卡片显示“未定位/未知”，中控不会派单，把车挪到站点/节点旁即可恢复。

### 3.4 全局按钮

- **暂停调度**：不再派新单、不再延长 permit；车端本地续租会随中控消息停止，
  租约到期后报 `LEASE_LOST`、进入 SAFE，当前任务置 FAILED；
- **恢复调度**：对 SAFE 车下发 `set_mode FLEET`，等车端上报 FLEET 后重新参与
  派单；被暂停打断的任务不会自动续跑，需要重新创建。FAULT 车不会被自动放行，
  请先人工确认并点“清除占用”；
- **紧急停止**：所有车下发 cancel + `set_mode SAFE`，任务置失败；确认现场后点
  “恢复调度”重新切回 FLEET。

### 3.5 地图

- 蓝点：站点；绿点：避让点；浅蓝点：待命位；
- 红线：已被小车预约的路段；
- 蓝色虚线：进行中的任务路径；
- 橙色圆圈：当前 permit 边界节点；
- 滚轮缩放、拖动平移、双击复位。

---

## 3.6 地图仓库（车端上传/拉取）

中控新增地图包仓库，供车端 Web 的“上传到中控 / 从中控拉取”使用：

```text
GET  /api/maps                 # 地图列表（名称、来源车号、上传时间、分辨率/origin）
POST /api/maps/upload          # 车端上传地图包
GET  /api/maps/latest          # 当前地图包
GET  /api/maps/<name>          # 指定地图包
POST /api/maps/<name>/current  # 切换中控页面当前显示的地图
POST /api/maps/<name>/apply    # 把 routes/stations 应用为调度路网（热重载）
```

地图包保存在 `central_maps/<name>/`，包含 `map.yaml`、`map.pgm`、
`stations.json`、`routes.json`、`markers.json`、`manifest.json` 和
`preview.png`。上传时会把 PGM 转成浏览器可显示的 PNG，并更新中控
`/api/config` 的 `map.image/resolution/origin`；中控 Web 通过 `map_rev`
自动刷新地图。

中控地图面板右上角的 **“更新调度路网”** 按钮会调用
`POST /api/maps/<name>/apply`：

- 读取当前地图包的 `routes.json` / `stations.json`；
- 保留原有 `robots`、`settings`、`map`、`version`；
- 校验每个机器人的 `home` 节点仍存在、站点能对应到节点；
- 要求当前没有进行中的任务，在线车处于待命/停止状态；
- 通过后热重载 `Scheduler`，并写回 `FLEET_CONFIG` 与生成的
  `demo_generated.json`（同名 `.bak` 备份）。

`graph_version` 不会自动改变；应用后各车仍需在车端 Web 点“从中控拉取”，
让本车 `routes.json`/`stations.json` 与中控一致。调度路网请以这个按钮为准，
不要再手工运行 `import_fleet_config.py` 去“更新中控”。

依赖新增 `pillow`，首次使用执行：

```bat
pip install -r requirements.txt
```

## 3.7 调度角色（厨房/餐桌/停靠点/避让点）

`demo-9x7` 只是配置里的版本字符串。实际调度路网以车端上传的地图包为准：
先在小车 Web 上传地图，再在中控点“更新调度路网”，中控的节点（n2、n6…）
和站点（1、2、3…）就来自这次上传。

之后打开中控 Web 顶部 **“调度角色”**（或 `http://<中控IP>:8000/roles`），
可以按真实地图给节点/站点分配语义：

- **站点角色**：厨房（取餐）、餐桌（送达）、其他；同时可改显示名
  （例如把站点 `1` 显示为“厨房”，站点 `2` 显示为“餐桌1”）。
  任务表单目前仍列出全部站点，不做角色过滤。
- **节点类型**：
  - 普通途经点 `waypoint`
  - 停靠点 `parking`：空闲待命、任务结束回位、避让时的候选位
  - 避让点 `passing_bay`：挡路时优先把空闲车挪到这里
  - 充电位 `charger`
- **小车待命位**：设置每台车的 `home` 节点。

保存会立即热重载调度并写回配置（`.bak` 备份），要求当前没有进行中的任务、
在线车处于待命/停止状态。`graph_version` 保持不变，车端不需要重新拉取地图。
重新上传地图并再次“更新调度路网”时，站点角色按站点名、节点类型按节点名保留。

接口也可以直接调用：

```text
POST /api/roles
{
  "stations": [
    {"name": "1", "display": "厨房", "role": "kitchen"},
    {"name": "2", "display": "餐桌1", "role": "table"}
  ],
  "node_types": {"n11": "parking", "n15": "passing_bay"},
  "robots": [{"id": "rb01", "home": "n11"}]
}
```

## 4. 调度策略（v1）

### 4.1 整条路径原子预约

任务出发前，中控一次性预约整条路径上的所有节点和边：

```text
p1 → n2 → n1        预约 p1、n2、n1 和两条边
```

预约不到就继续等待，不出发。

### 4.2 permit 分段授权

虽然整条路径已锁定，机器人只拿到 `permit_index` 之前的行驶许可；
中控按 `lookahead_nodes`（默认 3）逐段延长。这样：

- 网络断了/中控暂停，机器人最多走到当前许可节点就停；
- 机器人不会因为“前面还有路”而冲出授权范围；
- 中控可以随时安全地叫停车队。

permit 到路径末端后不会“用完就停发”：中控仍按 `lease_sec / 3`
（限制在 0.2~5 秒）周期性发送同下标的 permit 续租。租约表示“中控还在、
已授权的这一段继续有效”，不是“又前进了几个节点”。否则整条路径一次性
授权完后车端会在 `lease_sec` 到点时误报 `LEASE_LOST`，长路径必现。

### 4.3 死锁边界

v1 的不变量：

1. 小车只在节点等待，不在边中间等待；
2. 一辆车要么持有整条路径的预约，要么只在当前节点等待；
3. 不会出现“A 持有半条路等 B、B 持有半条路等 A”。

因此不会出现“各占半条路互等”的等待环。代价是并发度偏低：
一条长路径会被一辆车独占。

但这**不等于所有死锁都不可能**。如果 A 停在 X、B 停在 Y，而
A 的唯一路线必须经过 Y、B 的唯一路线必须经过 X，两车都会因为
“对方占着节点”而停在原地，形成头对头互等。v1 没有边中间倒车或
全局死锁恢复：两车都正在执行任务时只能人工介入；挡路的是空闲车时，
调度器会自动请求它让到避让位/待命位（下文）。

路径规划带**占用感知的备选路线搜索**：先算最短路，如果路径上有别的车
占用的节点或边，就把冲突全部加入禁行集合重新规划，最多尝试 12 次。
因此某台空闲车停在待命位挡住最短路时，其他车会绕行，而不是整队一起等。
如果所有备选路线都被占，任务进入 `WAITING_ROUTE`，等占用释放后自动重试。

**空闲车自动让路**：进入 `WAITING_ROUTE` 时，调度器会记录造成阻塞的
空闲车（连接正常、FLEET、无任务、`IDLE/DONE`、已定位、电量 ≥15%、
停在普通 waypoint 或没有取餐/送达任务的站点上；即使停在自己的 `home`，
只要挡住必经路线也会被请求让开，完成后自动回家），并给它发一条
`YIELD_REQUEST`。该车随后在附近找空闲目标，派一个
`move_reason=YIELD` 的移动任务让过去；界面上显示“让路 → 目标点”，
完成后任务消息是“让路完成”。

- 默认 `settings.auto_yield_any_node=true`：没有专用避让位时，所有空闲
  节点都可以临时让行，优先级为 `passing_bay` > `parking` > 普通
  `waypoint` > `station`（站点最后，且不能占用还有取餐/送达任务的站点、
  站点的 `staging` 节点或别人的 `home`）。这样不必为每个路口手工布置
  避让点；
- 让行目标会避开请求方（取餐/送达）路线上的节点，避免“刚让开又被堵”；
- 找不到可用目标（没有空闲节点，或路径被占）时**原地等待**，每 2 秒
  重试一次，不会把车判失败；
- 只移动空闲车，正在执行任务的车不会被赶走；站点和待命位上的车也不会
  被要求让路；
- 目标先按直线距离、再按类型排序，实际路径仍走占用感知搜索，不会穿过别人的预约；
- 让路车离开后，原本 `WAITING_ROUTE` 的任务在下一次 tick 自动重新规划，
  通常无需人工干预。

如果事件日志出现 `YIELD_REQUEST` 后紧跟 `YIELD_NO_TARGET`，任务卡片会显示
“无处让行，请加避让支路或人工移车”，说明挡路车附近没有物理空间可让。
典型场景是单通道地图：A 车停在终点站，B 车停在起点站，A 的回 home
路线必须经过 B，B 的送达路线必须经过 A，两边互等。调度器无法在一条
没有侧线的走廊上完成交换，只能：

1. 在小车 Web 路网编辑器里，从站点/通道节点拉出一个短支路，设为
   `parking` 或 `passing_bay`，把其中一辆车的 home 改到支路；
2. 或临时关闭挡路车的模拟窗口，在中控点该车的“清除占用”释放节点，
   让任务先跑完。

后续仍可升级为 k 条最短路 + 时间窗预约，或窗口预约 + 避让点排队，
但当前版本已经能处理“待命车挡住唯一最短路”和“空闲车停在通道上挡路”
的常见场景。

### 4.4 站点与待命位

- 站点同时只允许一台车占用；
- 小车送完餐会自动回 `home` 待命位，避免堵住餐桌；
- 如果空闲车停在通道上挡住别人，调度器会让它让到最近的空闲避让位/
  待命位（见 4.3），临时占用 `passing_bay`；
- 默认布局里 `p1~p4` 是四个独立待命位，配置在 `demo_layout.json` 的
  `parking` 里，可以改成任意数量、任意格点或格点外坐标；
- 真实场地建议每个站点配一个不挡出口的待命/排队位。

### 4.5 派单策略

- `fair_assignment = false`（默认）：在所有可用小车里选到取餐点路径最短的，
  单趟效率最高；如果总是同一批车空闲，会出现“近的车一直跑、远的车一直等”。
- `fair_assignment = true`（演示配置已开启）：先看“已派单次数”，再比距离。
  适合订单不饱和、希望每台车都参与的场景。
- `fairness_tolerance` 控制公平的严格程度（只在 `fair_assignment=true` 时生效）：
  - `0`：严格轮转，只允许派单次数最少的车接单；
  - `N`：派单次数落后不超过 N 次的车都可以参与比较，再按到取餐点的距离选最近的。
- 演示配置使用 `fairness_tolerance = 1`：如果最近的车只比最少的那台多跑过
  一趟，仍然派给最近的车；只有次数差达到 2 次才强制换车。这样既能轮转，
  又不会出现“小车01 就在厨房边上，却派 16 米外的小车03 去取餐”的情况。
  想要完全按最快响应派单，直接把 `fair_assignment` 设为 `false`。

### 4.6 当前限制

- 节点/边容量固定为 1（`capacity` 字段已预留，尚未实现多车容量）；
- 单一取餐口/单一缓冲节点会成为吞吐瓶颈；多车高并发时建议拆成多个取餐位
  （如 `kitchen1`、`kitchen2`）或增加独立排队位；
- 站点没有多级排队，站点被占时任务在待命位等待；
- 不支持边中间倒车/会让；占用感知重规划会绕开被占节点/边，空闲车可被
  调度器请求让到 `passing_bay`/`parking`；
- 让路目标按直线距离选“最近可用”，不做全局最优；让路车可能绕远，且
  同一时刻多台车被请求让路时没有排队/轮流机制；
- 挡路的如果是正在执行任务的车，调度器不会打断它，只能等它通过，或
  人工接管；
- 备选路线只按距离最短选择，不会评估绕行造成的拥堵或时间成本；
- 任务/事件在内存中，中控重启后丢失；
- 单中控，无主备；
- 示例没有鉴权/TLS。

---

## 5. 配置说明

演示有两种配置：

- `config/demo_layout.json`：**人写的布局**，只描述格子、点位和小车，推荐改这个；
- `config/demo_generated.json`：`tools/build_demo.py` 生成的完整配置，
  包含每个节点、每条边、站点缓冲位，供中控和模拟车读取。

旧版 `config/demo.json` 仍保留，`tests/test_core.py` 使用它，不影响新演示。

### 5.1 演示布局 demo_layout.json

默认布局（节选）：

```json
{
  "version": "demo-9x7",
  "grid": {
    "cols": 9,
    "rows": 7,
    "spacing_x": 2.0,
    "spacing_y": 2.0,
    "origin_x": 0.0,
    "origin_y": 0.0
  },
  "stations": [
    {"name": "kitchen", "display": "厨房", "at": [0, 0]},
    {"name": "table1", "display": "餐桌1", "at": [8, 0], "staging": [7, 0]},
    {"name": "vip", "display": "包间", "x": 18.0, "y": 3.0}
  ],
  "passing_bays": [
    {"at": [4, 2]},
    {"name": "bay2", "x": 8.0, "y": 14.0}
  ],
  "parking": [
    {"name": "p1", "at": [1, 1]},
    {"name": "p9", "x": -2.0, "y": 6.0}
  ],
  "robots": [
    {"id": "rb01", "name": "小车01", "home": "p1"},
    {"id": "rb09", "name": "小车09", "home": "p9"}
  ],
  "settings": {
    "fair_assignment": true,
    "fairness_tolerance": 1,
    "lease_sec": 10.0
  }
}
```

字段说明：

| 字段 | 说明 |
|---|---|
| `grid` | 自动生成 `cols x rows` 个格点，名字按行优先是 `n1..n{cols*rows}`，相邻格点自动连边 |
| `stations[].at` | 格点坐标 `[列, 行]`，从 0 开始；厨房/餐桌/充电位都只是普通站点，名字和数量随便改 |
| `stations[].x/y` | 格点外的坐标（米）；生成器会连一条支路到最近格点 |
| `stations[].staging` | 可选，进站缓冲位；可写节点名或 `[列, 行]`，必须和站点相邻 |
| `passing_bays` | 避让点，可写 `at` 或 `x/y`；格点外会自动命名 `bay1..` 或使用 `name` |
| `parking` | 待命位，可写 `at` 或 `x/y`；`name` 供小车 `home` 引用 |
| `robots` | 模拟小车；`home` 填停车场名字或任意节点名，ID 不能重复 |
| `settings` | 覆盖 5.6 的调度参数，没写的用默认值 |
| `map` | 可选，和 5.7 的真实地图配置相同 |

站点/待命位/避让点还可以额外写 `yaw`（弧度，停靠朝向），不写默认 0。

生成规则：

- 一个格点只能放一个站点/待命位/避让点，重复会报错并指出是哪两个点位；
- 站点不写 `staging` 时，自动在相邻格点里选**离厨房最近**的一个作为缓冲位，
  并避开其他特殊点位；这样餐桌的进站方向朝向取餐口，不会为了到桌子另一侧
  而绕圈。没有 `kitchen` 或厨房在格点外时，退回右/左/下/上的顺序；
- 格点外的点会生成一条到最近格点的双向支路，节点名默认用点位的 `name`；
- 生成后的小车 `home` 是实际节点名：格点上的待命位会变成 `n*`，
  格点外的待命位保留 `p1` 这样的名字；
- 布局错误会直接打印中文原因，不会启动中控。

生成配置：

```bat
python tools\build_demo.py
python tools\build_demo.py --layout config\my_layout.json --out config\my_demo.json
```

查看当前所有点位、缓冲位和空闲格点：

```bat
python tools\build_demo.py --list
```

它会输出每个站点/待命位/避让点所在的格点，以及整张图还剩哪些空格点。
改完布局后重新运行 `start_demo.bat` 会自动重新生成；手动模式则先跑
`build_demo.py`，再重启中控和模拟车。

也可以直接在 Web 端点右上角 **“布局配置”**（`http://127.0.0.1:8000/layout`）：
用表单增删站点/待命位/避让点/小车，改格子和调度参数，点“验证”查看
生成结果，再点“保存并生成”。保存会写入 `demo_layout.json` 和
`demo_generated.json`，上一版布局备份为 `demo_layout.json.bak`。

保存**不会热更新正在运行的中控**，需要关闭 Fleet Center 和模拟车窗口，
重新运行 `start_demo.bat`。保存接口默认只允许在中控本机操作；如果确实要
从局域网保存，设置 `FLEET_ALLOW_REMOTE_LAYOUT=1`（不建议在无鉴权的环境使用）。

#### 常见修改

**只改界面显示的名字**：改 `display`，`name` 是内部唯一 ID，可以不动。
例如把“餐桌1”显示成“餐桌2”：

```json
{"name": "table1", "display": "餐桌2", "at": [8, 0]}
```

只改 `display` 不影响任务 API、已有任务和小车配置。注意 `display` 不强制
唯一：如果原来的 `table2` 还在，又把这个改成“餐桌2”，下拉框会出现两个
“餐桌2”；这种情况要同时改或删掉原来的 `table2`。

**连内部名字一起改**：`name` 必须全布局唯一。当前已经有 `table2`，
所以不能直接把 `table1` 的 `name` 改成 `table2`；可以改成 `table_x2`，
或者先把原来的 `table2` 改成别的名字。

**新增餐桌**：在 `stations` 数组里追加一项，选一个空闲格点：

```json
{"name": "table5", "display": "餐桌5", "at": [5, 3]}
```

保存后重跑演示，任务下拉框会自动出现“餐桌5”。

**新增厨房2/厨房3**：同样在 `stations` 里追加，`name` 和 `display` 都要唯一：

```json
{"name": "kitchen2", "display": "厨房2", "at": [2, 0]},
{"name": "kitchen3", "display": "厨房3", "at": [2, 1]}
```

多个厨房会同时出现在取餐点下拉框里。Web 端默认仍优先选 `kitchen`，
没有 `kitchen` 时选第一个站点。

**交换两个餐桌的位置**：交换它们的 `at` 即可，缓冲位会自动重新选：

```json
{"name": "table1", "display": "餐桌1", "at": [8, 3]},
{"name": "table2", "display": "餐桌2", "at": [8, 0]}
```

**新增避让位**：在 `passing_bays` 数组里追加：

```json
{"name": "bay3", "at": [3, 4]}
```

`name` 可选，主要用于地图显示。避让点是普通可等待节点（绿色标记），
调度器在空闲车挡路时会优先让它让到这里；车不会在边中间倒车，而是从
当前节点沿路网开到避让位。避让位建议做成格点外的支路（`x/y` 或带
`at` 的独立点位），不要放在主通道上，否则让路车自己又会挡住主路。

**格点外加点**：用 `x/y`（米），生成器会自动连一条支路到最近格点：

```json
{"name": "table6", "display": "餐桌6", "x": 18.0, "y": 4.0}
```

默认格点坐标是 `x=列*2, y=行*2`。格点外点位会多一条支路，缓冲位默认就是
支路连接的格点。

**新增小车**：先往 `parking` 数组追加一个待命位：

```json
{"name": "p5", "at": [2, 3]}
```

再往 `robots` 数组追加一台车，`home` 填待命位名字：

```json
{"id": "rb05", "name": "小车05", "home": "p5"}
```

`start_demo.bat` 会按 `robots` 自动多开一个模拟车窗口。

> 一个格点只能放一个站点/待命位/避让点。放重了生成器会报错，并直接列出
> 几个空闲格点；也可以先用 `build_demo.py --list` 看全图占用。

### 5.2 节点（生成后的完整配置）

```json
{"name": "n2", "x": 2.0, "y": 0.0, "yaw": 0.0, "type": "waypoint"}
```

`type`：

- `waypoint`：普通路点；
- `station`：站点，配 `station`/`staging_node`；
- `passing_bay`：避让点；
- `parking`：待命位。

### 5.3 边

```json
{"a": "n2", "b": "n3", "direction": "both", "via": [[3.0, 0.5]]}
```

- `direction`: `both` / `a_to_b` / `b_to_a`；
- `via`: 折线中间点，用于弯道/靠边；
- 边长由节点和 via 自动计算。

### 5.4 站点

```json
{"name": "table1", "display": "餐桌1", "node": "n9", "staging_node": "n8"}
```

- `node` 是站点停靠点；
- `staging_node` 是进站前的缓冲点；规划时会强制经过它，
  保证站点被占时机器人能在缓冲点等待（当前 v1 站点被占时任务会在待命位等待）。

### 5.5 小车

```json
{"id": "rb01", "name": "小车01", "home": "n11"}
```

`home` 必须是路网节点；建议使用独立 `parking` 节点。

### 5.6 参数

| 参数 | 演示默认 | 说明 |
|---|---|---|
| `lookahead_nodes` | 3 | permit 一次向前授予几个节点 |
| `lease_sec` | 10 | 通行许可租约 |
| `heartbeat_timeout_sec` | 6 | 心跳超时判离线 |
| `blocked_fault_sec` | 30 | 阻塞超时判故障 |
| `auto_load_sec` | 4 | 自动确认装载秒数，0=人工 |
| `min_battery_voltage` | 11.0 | 派单/让路的最低电压（V）。当前 12V 车用 11.0；24V 车型建议改回约 15.0 |
| `fair_assignment` | true | true=优先派给派单次数少的小车，避免某台长期闲置；false=只选路径最短的车 |
| `fairness_tolerance` | 1 | 仅公平派单时生效：派单次数落后不超过 N 次的车仍可参与距离比较；0=严格轮转 |
| `node_report_max_dist` | 1.0 | 旧版车端不带节点名时，中控按位姿找最近节点的最大距离（米）；新版车端由车端自行按 `idle_node_max_dist` 判断 |
| `auto_yield_any_node` | true | 没有专用避让位时，空闲车可临时挪到任意空闲节点（含站点，站点排最后）；false 时只让到 `passing_bay`/`parking` |
| `permit_renew_sec` | 自动 | permit 续租间隔，只读；按 `lease_sec/3` 计算并限制在 0.2~5 秒，不需要手写 |

生成器会补齐上表默认值；如果直接手写合并配置，缺失项由调度器兜底
（`auto_load_sec=3`、`fair_assignment=false`、`fairness_tolerance=0`）。

### 5.7 换真实地图

1. 把机器人建图得到的 `map.pgm` 转成 `static/map.png`；
2. 配置：

```json
"map": {"image": "map.png", "resolution": 0.05, "origin": [-5.66, -5.39]}
```

3. 用现有 `routes.json` / `stations.json` 生成节点、边、站点；
4. 所有机器人和中控使用同一份 `routes.json`/`stations.json`；
5. 把 `version` 改成地图/站点/路网的 SHA-256（示例是手工字符串）。

UI 会把 PNG 画在路网下面。ROS 地图的 `origin` 是左下角，UI 已按此处理。

---

## 6. HTTP API

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/` | 客户操作端 |
| GET | `/layout` | 布局配置页（表单编辑 `demo_layout.json`） |
| GET | `/api/health` | 健康检查 |
| GET | `/api/config` | 地图/站点/路网/小车配置 |
| GET | `/api/layout` | 读取布局文件和路径信息 |
| POST | `/api/layout/validate` | 验证布局，不写文件 |
| PUT | `/api/layout` | 保存布局并生成配置（默认仅本机） |
| GET | `/api/state` | 完整快照（机器人/任务/事件/预约） |
| POST | `/api/tasks` | 创建任务 `{pickup,dropoff,priority}` |
| POST | `/api/tasks/{id}/cancel` | 取消任务 |
| POST | `/api/tasks/{id}/confirm_load` | 确认装载 |
| POST | `/api/robots/{id}/takeover` | 抢占控制权/人工接管（车端本地锁定时 409） |
| POST | `/api/robots/{id}/clear_unknown` | 清除占用/交回调度（车端本地锁定时 409） |
| POST | `/api/debug/block/{id}` | 模拟阻塞（演示） |
| POST | `/api/system/pause` | 暂停调度 |
| POST | `/api/system/resume` | 恢复调度 |
| POST | `/api/system/emergency_stop` | 紧急停止 |

WebSocket：

- `/ws/ui`：操作端，服务端每 0.5 s 推送快照；
- `/ws/robot/{robot_id}`：机器人，协议见
  [ROBOT_INTEGRATION.md](ROBOT_INTEGRATION.md)。

---

## 7. 接入真车

见 [ROBOT_INTEGRATION.md](ROBOT_INTEGRATION.md)。核心步骤：

1. 每台车 `ROS_DOMAIN_ID` 唯一 + `ROS_LOCALHOST_ONLY=1`；
2. 车端新增 `ExecuteRoute` / `ExtendPermit` / `SetFleetMode` 服务和
   `FleetRobotState` / `FleetEvent` 消息；
3. 改造 `route_follower`：按 `permit_index` 停车、报 `NODE_PASSED`、
   租约过期停车；
4. 跑 `fleet_agent`，主动连 `ws://<WindowsIP>:8000/ws/robot/<id>`；
5. 中控不需要装 ROS，机器人也不需要开放入站端口。

如果暂时不想改 `route_follower`，可先走“阶段 A”降级方案（中控整路径预约
+ 车端租约看门狗），详见文档第 5 节。

---

## 8. 上生产前的检查清单

### 安全

- [ ] 机器人本地急停、避障、防跌落优先于中控；
- [ ] `lease_sec` 看门狗在车端真正生效，失联必停；
- [ ] 中控急停/暂停/人工接管经过现场验证；
- [ ] 每台车有物理急停和人工遥控；
- [ ] 站点/通道现场实测，待命位不挡出口；
- [ ] 网络断开、Windows 重启、中控崩溃三种故障演练。

### 网络与安全

- [ ] Windows 固定 IP / DHCP 保留；
- [ ] 机器人所在 VLAN 与办公网隔离；
- [ ] 中控 8000 端口只对机器人网段开放；
- [ ] 加 Token/反向代理 HTTPS；示例默认无鉴权；
- [ ] 机器人 Web/rosbridge 不要暴露到车队网段之外；
- [ ] Windows 防火墙只放行必要端口。

### 可靠性

- [ ] 中控做成 Windows 服务（NSSM / 任务计划程序“计算机启动时”）；
- [ ] 关闭 Windows 睡眠/休眠，配 UPS；
- [ ] 任务/事件落 SQLite，重启可恢复；
- [ ] 配置文件和地图定期备份；
- [ ] 日志轮转、磁盘空间监控；
- [ ] NTP 统一时间（日志和租约排查）；
- [ ] 主备中控/双机切换方案（v1 单中控）。

### 运维

- [ ] 地图/站点/路网版本号 = SHA-256，全车队一致才允许上线；
- [ ] 换图流程：停调度 -> 更新所有车 -> 更新中控 -> 版本校验 -> 恢复；
- [ ] 每台车有唯一 ID，和现场标签一致；
- [ ] 故障车处理 SOP：接管 -> 清除占用 -> 人工挪车 -> 交回调度；
- [ ] 每日检查电池、里程、定位丢失、阻塞事件。

---

## 9. 测试

### 单元测试

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

覆盖：最短路、路径几何、站点缓冲、预约冲突、等待环、完整配送流程、回位、
接管/清除、人工挪车后的位置恢复、布局生成器（默认 9x7、格点外点位、
自动缓冲位、非法布局报错）、Web 布局编辑器的校验/本机保存/备份、
permit 续租、避开占用节点/边的备选路径、绕行失败时保持等待、
公平派单的严格轮转与 `fairness_tolerance` 容差、空闲车让到避让位后原任务
自动恢复、没有空闲安全点或挡路车正在执行任务时不强行挪车。

### 端到端冒烟

```bat
.venv\Scripts\python.exe tools\smoke_test.py
.venv\Scripts\python.exe tools\smoke_test.py --layout config\my_layout.json
```

测试会按布局生成临时配置，启动中控和布局里的所有模拟车，自动选厨房
（没有 kitchen 就选第一个站点）到最远站点的任务，校验任务完成、小车回到
自己的待命位、最终占用正好是所有待命位，并检查 permit 最大未续租间隔
不超过一个续租周期。默认布局是 4 台车。

慢速长路径（最容易暴露租约问题）建议这样跑：

```bat
.venv\Scripts\python.exe tools\smoke_test.py --speed 0.8 --timeout 180
```

### 实时监控

```bat
.venv\Scripts\python.exe tools\monitor.py
.venv\Scripts\python.exe tools\monitor.py --once
.venv\Scripts\python.exe tools\monitor.py --interval 0.5 --robot rb01
.venv\Scripts\python.exe tools\monitor.py --json --once
```

每行显示小车模式、导航状态、当前节点、`节点下标/许可下标`、许可距
（距上次续租的秒数）、估算租约剩余、心跳、任务和最近事件；`FAILED`、
`LEASE_LOST` 等异常事件会带 `!!` 前缀。正常行驶时“许可距”应小于
“续租”间隔（默认约 3.3 秒），不会一路涨到 `lease_sec`。

### 模拟车参数

```bat
python tools\sim_robot.py --id rb01 --speed 1.5
python tools\sim_robot.py --id rb01 --config config\demo_generated.json --speed 1.5
python tools\sim_robot.py --id rb01 --block-at n8 --block-sec 12
python tools\sim_robot.py --id rb01 --start n1
```

---

## 10. 目录结构

```text
fleet_center/
├─ run.py                      # 启动入口
├─ start.bat                   # 只启动中控
├─ start_demo.bat              # 生成配置 + 中控 + 布局里的模拟车 + 浏览器
├─ start_realmap_demo.bat      # 真实地图配置 + 中控 + 虚拟小车（不重建布局）
├─ requirements.txt
├─ config/
│  ├─ demo_layout.json         # 可配置布局（格子/站点/待命位/避让点/小车）
│  ├─ demo_generated.json      # build_demo.py 生成，start_demo.bat 使用
│  └─ demo.json                # 旧版固定演示配置（单元测试用）
├─ fleet_center/
│  ├─ models.py                # Node/Edge/Task/Robot/Event
│  ├─ graph.py                 # Dijkstra、路径几何
│  ├─ reservations.py          # 节点/边预约、等待环检测
│  ├─ scheduler.py             # 派单、permit、回位、故障处理
│  └─ server.py                # FastAPI + WebSocket
├─ static/
│  ├─ index.html
│  ├─ style.css
│  ├─ app.js
│  ├─ layout.html              # 布局配置页
│  ├─ layout.css
│  └─ layout.js
├─ tools/
│  ├─ build_demo.py            # 布局文件 -> 完整路网配置
│  ├─ run_demo.py              # 一键启动演示
│  ├─ sim_robot.py             # 模拟小车
│  ├─ monitor.py               # 实时监控许可/租约/心跳/异常事件
│  ├─ robot_agent_example.py   # 真车 fleet_agent 骨架
│  └─ smoke_test.py            # 端到端测试
├─ tests/
│  ├─ test_core.py
│  ├─ test_demo_builder.py
│  ├─ test_layout_editor.py    # Web 布局编辑器后端测试
│  ├─ test_lease_renewal.py    # permit 续租回归测试
│  ├─ test_alternate_route.py  # 避开占用节点的备选路径测试
│  ├─ test_yield.py            # 空闲车挡路时自动让路测试
│  └─ test_authority.py        # 车端抢占/释放控制权测试
├─ ROBOT_INTEGRATION.md        # 真车接入说明
└─ README.md
```

---

## 11. 可选：打包成 exe

示例按源码运行设计。若要打包：

```bat
pip install pyinstaller
pyinstaller --onedir --add-data "static;static" --add-data "config;config" --hidden-import tools.build_demo run.py
```

`--onedir` 比 `--onefile` 更稳；把 `static/`、`config/` 放在 exe 同目录，
或修改 `server.py` 的 `BASE_DIR` 以支持 `sys._MEIPASS`。
生产更推荐直接跑源码 + Windows 服务，便于升级和看日志。
