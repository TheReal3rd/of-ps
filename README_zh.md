# of-ps

这是 [byzp/of-ps](https://github.com/byzp/of-ps) 的分支。英文说明见 [README.md](./README.md)。

相对上游，本分支增加了：

- 独立端口 `21110` 的管理面板（公告、邮件、定时命令、踢人、封禁、禁言）。不占用游戏 HTTP `21000` 和游戏 TCP `11033`。
- 无图形界面可启动：`python main.py --no-panel`。缺少 tkinter 不会再把进程打崩。
- 远程玩家经本机 `127.0.0.1` 进入，再由 TLS 端口 `21011` 接到这台服务器。
- 登录口令改为 PBKDF2，照片按原图返回，广场点赞按每位园主单独计算每日次数并显示园主名字。
- 可选的每月轮换两个不同的限定卡池（`GACHA_BANNER_ROTATE`，默认关）。
- `ForceUpdateConfig.json` 使用与客户端一致的版本，而不是把玩家送到商店。

玩法修复（相对上游，客户端会卡住或扣错的部分）：

- 登录回到广场，不再把花园白天场景粘在下次登录上。风车教程离开时先清教程标记并立刻回包，避免十几秒无响应后又被送回教程场景。
- 只带目标玩家 id 也能进入对方广场。大世界频道保持 1，不会被分到私人频道后看不到别人。
- 委托接取会推任务通知，领取前必须已完成。旧存档里“已完成但没领奖”的记录会先修好。
- 外观只更新客户端这次送来的字段，坐骑会显示出来。染色默认消耗改为 1，固定色保持原色。
- 生活技能强制学完不会把冷却又打开。钓鱼只有钓到才扣鱼饵，取消抛竿不会再发奖励。
- 角色成就大师轨先解锁再记购买次数，避免商店显示已买但成就仍锁着。发奖失败会退回领取记录。
- 扭蛋机按折扣价扣费，只扣成功的抽数。宝箱打开后不会是空的。
- 登录不再反复弹出已经看过的解锁提示。禁言和封禁在重新登录后仍然有效。

## 部署方法

1. 项目使用 Protocol Buffers 定义网络通信格式。需要先安装 `protoc` 编译器，将项目中的协议文件（`proto/net.proto`）编译为Python可用的代码。

   1. 下载[protoc](https://github.com/protocolbuffers/protobuf/releases)

   2. 解压并将bin所在目录添加到环境变量

   3. 验证

      ```bash
      protoc --version
      libprotoc 33.2
      ```

   4. 在cmd中进入项目的proto文件夹编译net.proto (仅需net.proto，cfg.proto用于转换一些asset)

      ```bash
      cd proto
      protoc net.proto --python_out .
      ```

2. 从[releases](https://github.com/byzp/of-ps/releases)下载最新的data.zip，解压到项目的resources文件夹，请勿使用其他来源的资源，一些字段可能存在差异导致无法运行

   1. 目录结构表现为：

      ```bash
      of-ps
      ├─ .gitignore
      ├─ LICENSE
      ├─ README.md
      ├─ Redirect.py
      ├─ build.bat
      ├─ config.py
      ├─ handlers
      ├─ http_server
      ├─ main.py
      ├─ network
      ├─ proto
      │    ├─ __init__.py
      │    ├─ cfg.proto
      │    ├─ net.proto
      │    └─ net_pb2.py
      ├─ requirements-client.txt
      ├─ requirements-server.txt
      ├─ resources
      │    ├─ data
      │    └─ webstatic
      ├─ server
      ├─ tools
      └─ utils
      ```

3. 进入项目目录下，创建虚拟环境并安装所需依赖

   1. 使用venv

      ```bash
      python -m venv venv
      .\venv\Scripts\Activate.ps1
      pip install -r requirements-server.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
      pip install -r requirements-client.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
      ```

   2. 使用conda

      ```bash
      conda create -n overfield python=3.10
      conda activate overfield
      pip install -r requirements-server.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
      pip install -r requirements-client.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
      ```

4. 开启一个命令行窗口，启动服务器（不要关闭此命令窗口）

   ```bash
   python main.py
   ```
   
5. 用跨平台启动器（推荐，不必再开 mitmproxy）

   在仓库根目录（`of-ps-main` 上一级）：

   - **Linux:** `./launch.sh` 或 `python3 launcher_gui.py`
   - **Windows:** `launcher.bat` 或 `python launcher_gui.py`

   启动器会把客户端改成 `https://HOST:PORT`、编译 connect 钩子
   （Wine 下 `redir_connect.so` / Windows 原生 `tools/redir_connect.dll`），
   并尽量信任 of-ps 自签登录证书，以 `OF_LOGIN_SSL=1` 启动私服。

   可选旧路径：GUI 勾选 “Use mitmproxy”，或 `./launch.sh --cli --mitm`。
   Windows DLL：`tools\build_redir_win.bat`（MinGW 或 MSVC）

6. 手动启动游戏客户端

   1. 找到 taptap 游戏文件夹中的 `launcher.exe` 运行
   2. 例如 `E:\TapTap\PC Games\176228\launcher.exe`
   推荐用第 5 步，以便自动打上 HTTPS 补丁与 connect 钩子。

## 可用控制台命令

所有可用命令均定义在 [`utils/cmd.py`](./utils/cmd.py) 与 [`utils/cmd_exec.py`](./utils/cmd_exec.py) 中。

- 给予玩家物品, item_id 可在 `resources/data/String_Simplified.json` 搜索物品名称寻找 (give all all 可导入全部物品)
   ```
   give player_id/all item_id/all [num]
   # give 1000001 102 100        # 给指定玩家指定物品
   # give all 108                # 给所有玩家指定物品
   # give all all                # 给所有玩家发放全部物品
   ```
- 放烟花, id 可在 `resources/data/FireworksParty.json` 找到
   ```
   firework id [dur_time] [start_time]
   ```
- 设置场景时间, num 的取值范围为 1-86400 (秒)
   ```
   time num
   ```
- 传送 (常规场景), scene_id 可在 `resources/data/Scene.json` 找到
   ```
   tp player_id/all scene_id [channel_id]
   ```
- 传送 (秘境/副本), dungeon_id 可在 `resources/data/Dungeon.json` 找到
   ```
   tpd player_id/all dungeon_id
   ```
- 踢出玩家
   ```
   kick player_id/all
   ```
- 显示已连接的玩家
   ```
   players
   ```
- 显示互联的其他服务器
   ```
   link
   ```
- 手动保存数据到数据库
   ```
   save
   ```
- 停止服务器
   ```
   stop
   ```
- 显示此帮助信息
   ```
   help
   ```


## 可选操作

- 互联模块允许服务器之间相互发现和连接，各个服务器的玩家可以在同一场景交互, 需要编译utils/kcp的扩展(如果频繁出现断线问题，请增大utils/kcp/_kcp.c第69行的KCP_MINRTO, 然后重新编译)
    ```
    python utils/kcp/setup.py build_ext --inplace
    ```

## 

[![Discord](https://img.shields.io/badge/Discord-%235865F2.svg?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/FvsjdMMCY6)