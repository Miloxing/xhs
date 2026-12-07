# Muse scheduled task `xhs-liveness`

The only thing that survives a VM swap and starts `xhs-rebuild.sh` again
(`xhs-watch.timer` lives in /etc and is lost with the VM).  It is stored in
Muse's scheduler, not on disk; recreate it in a Muse chat with the body below.

- title: xhs 5 分钟验活与重建
- schedule: every 5 minutes, created 2026-12-08 ~00:58
- delivery: the Muse side chat "部署 xhs 7x24 直播录制"

Body (verbatim):

```text
每 5 分钟一轮，维护 xhs 录制与上传服务。按顺序做：

1. 若 /home/hatch/workspace/xhs.enabled 不存在：不要检查、不要启动 xhs-recorder / xhs-upload 服务，本轮结束。
2. 若 xhs.enabled 存在，检查 systemctl is-active xhs-recorder.service 和 xhs-upload.service。任一未运行，跑 /home/hatch/workspace/xhs-rebuild.sh 恢复，再继续。
3. 恢复后复查：两个服务都应为 active；若仍未运行，给出 systemctl status 的关键行。
4. 报告规则：一切正常且无重建时，不向用户发消息。只在以下情况才在这个对话里告诉用户：服务被重建了、重建失败、或复查仍未运行。不要在正常轮次发消息，不要重建 venv，不要启动未启用的 xhs，不要碰 fic、fic-redis 或 sing-box/VPNGate 的任何服务和任务。
```
