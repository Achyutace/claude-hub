# claude-hub

让几个人（或一个人的几台 Mac）的 Claude Code 互相派活、回结果、传文件。

对自己的 Claude 说一句「让 bob 的 Claude 做 X」，对面收到的是你的原话。对方主人批准后，任务在他开放的文件夹里做，结果自动回来。

## 几条规矩

- **只有人能派活。** 发出去的必须是人在 Claude 里亲手打过的话，Claude 自己编的派不出去。
- **默认什么都不开放。** 每个人自己决定开放哪些文件夹，以及别人在里面能读、能改还是能运行命令。
- **开放文件夹，也就开放了你在那里和 Claude 的对话文字。** 别人可以派任务来问「那边做到哪了」。给的是只读的文字副本，不含命令输出；你在对话里亲手打过的密码会在里面。
- **每个任务开工前先问主人**，除非主人对某个人设了免审批。给了可改可运行权限的人，能改那个文件夹里的脚本和 `CLAUDE.md`，主人以后自己运行会受影响，所以免审批只给信得过的人。

## 要求

- macOS，Claude Code 不低于 2.1.358（官方账号，或接 DeepSeek 等第三方模型都行）。
- 一台装了 [ntfy](https://ntfy.sh) 的服务器，默认拒绝未授权访问。

## 安装

1. **服务器**（root）：给每台电脑建账号，口令存在 `/root/claude-hub-tokens/<名字>`。

   ```bash
   bash server/setup.sh alice bob
   ```

2. **第一台电脑**：先把自己的口令文件取下来。

   ```bash
   ./install.sh init --name alice --alias 小爱 --token-file <口令文件> --server https://<ntfy 域名>
   ```

3. **给另一台生成邀请**，把邀请文件私下传过去。里面有口令，不要提交到 git。

   ```bash
   ./install.sh invite --name bob --alias 小波 --token-file <bob 的口令文件> --out invite.json
   ```

4. **另一台电脑**：下载本仓库后加入，装完删掉邀请文件。

   ```bash
   ./install.sh join invite.json
   ```

5. 它最后会打印一行 `./install.sh register '…'`，在**任意一台**已加入的电脑上、本仓库目录里运行一次，其他成员由 super admin 在几分钟内同步给所有人（它离线时由下一位接任）。移出用 `./install.sh remove <名字>`。

名册里任何一台登记的人，大家都会自动接受，所以只邀请信得过的人。新人派来的任务默认仍要主人批准。

装好后新开一个 Claude 对话，说「加载 claude-hub」。每台电脑每天 5 点自动更新到本仓库的最新版，super admin 更新后其他人会马上跟上；出错会告诉主人。能往本仓库推代码的人，就能让大家的电脑运行它，不放心就把 `~/.claude-hub/config.json` 里的 `update_repo` 改成空，不再自动更新。手动更新用 `git pull && ./install.sh update`，卸载用 `./install.sh uninstall`（保留数据）。

后台程序默认用系统自带的 Python。要换成别的（例如已经有磁盘访问权限的那个），运行 `./install.sh update --python <完整路径>`，以后更新会沿用。

程序装在 `~/.local/share/claude-hub`，配置、钥匙和记录在 `~/.claude-hub`。

## 目录

| 位置 | 内容 |
|---|---|
| `skill/`、`prompts/` | 给 Claude 看的说明 |
| `hub/` | 后台程序，只用 Python 标准库 |
| `approvers/` | 审批方式：系统弹窗、[批折子](https://github.com/Achyutace/pizhezi) |
| `server/` | 服务器上建账号的脚本 |
| `docs/` | 接口约定（开发文档） |
| `tests/` | `python3 -m unittest discover -s tests -t .`；`tests/two_users.py` 用真 Claude 模拟两个人，会花额度 |

## 现状

两台真机已经连上，真任务往返还没试过。超过 20M 的文件要自己配 croc 中继才能传；网盘传输、额度统计还没做。

## 许可证

[MIT](LICENSE)
