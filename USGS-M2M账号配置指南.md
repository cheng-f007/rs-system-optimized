# USGS M2M 账号配置指南（Landsat 8/9 L1 检索 + 整包下载）

> 适用场景：你希望在系统中检索并下载 **Landsat 8/9 的 Level-1（L1 TOA）整包**，且不想再被自动切到备用通道。
>
> 结论先行：**L8/9 的 L1 只有 USGS 主通道（M2M）有**。公共镜像（Planetary Computer / AWS）的 L1 只覆盖 Landsat 1–5（1972–2013），所以你在 USGS 官网搜得到、系统却提示"没有"——根因是系统没配 M2M 账号，自动降级到了备用通道。

## 为什么必须配这个账号

| 你的诉求 | 备用通道（当前） | 主通道（配好后） |
|---|---|---|
| 搜 L8/9 的 L1 | ❌ 公共镜像无 L8/9 L1，永远搜不到 | ✅ USGS 官方目录，完整 |
| 整包下载 | ⚠️ 只能逐文件下 GeoTIFF，无官方整包 | ✅ 官方产品 ZIP 整包 |
| 快视图/图册 | ✅ 可用（已改用 PC 匿名预览） | ✅ 可用（后端代理绕开登录） |

配一次账号，L1 检索 + 整包下载全部满足。

## 第 1 步：注册 USGS ERS 账号

1. 打开 <https://ers.cr.usgs.gov/>，点击 **Create Account / 注册**。
2. 填写邮箱、姓名、国家等信息，提交后到邮箱点验证链接激活。
3. 用注册的邮箱和密码登录 ERS。

> 已有 EarthExplorer 账号可直接用同一账号登录 ERS（二者通用）。

## 第 2 步：申请 M2M API Token（用于登录）

USGS 已废弃"用户名+密码"方式，**M2M 必须用 Application Token**。

1. 登录 ERS 后进入 **Profile**（个人主页）。
2. 找到 **Application Tokens** 区域，点击 **Create Application Token**。
3. 填写：
   - **Token Name**：随意，如 `rs-system`
   - **Token Expiration**：留空（永不过期）
   - **Token Scope / Allowed Applications**：**务必勾选 `M2M API`**
4. 点 **Generate Application Token**，生成后 **60 秒内复制保存**（之后无法再查看）。
5. 若超时未复制：撤销该 Token 重新生成一个。

> 官方说明见 [USGS M2M Application Token 文档](https://d9-wret.s3.us-west-2.amazonaws.com/assets/palladium/production/s3fs-public/media/files/M2M_Application_Token_Documentation_072024.pdf)。

## 第 3 步：申请 MACHINE 访问权限（用于下载整包）

> ⚠️ 这一步决定能不能**下载**。只有 Token 没申请 MACHINE 权限时：能检索、能看结果，但下载接口返回 403。审核约 1–3 天。

1. 在 ERS 主页点 **Access Request** 标签页。
2. 找到 **MACHINE** 角色，点申请/Submit，填写用途问卷（说明是科研/项目用途即可）。
3. 等待审核通过（邮件通知）。有效期 1 年，到期需续。

## 第 4 步：在系统里填写凭据

1. 打开本系统 → 左侧 **设置** 页。
2. 填写：
   - **Landsat 用户名**：ERS 账号邮箱
   - **Landsat M2M Token**：第 2 步生成的 Token
3. 点 **保存设置**。凭据仅存本机 `data/credentials.json`，留空表示保持不变。
4. 重新打开命令行验证（可选）：
   ```bash
   curl -sS -X POST https://m2m.cr.usgs.gov/api/api/json/stable/login-token \
     -H "Content-Type: application/json" \
     -d '{"username":"你的邮箱","token":"你的Token"}' | head -c 200
   ```
   返回含 `data` 字段即登录成功。

## 第 5 步：检索并下载整包

1. 回到 **数据检索** 页，数据源选 **Landsat 8/9 C2 L2**（radio）。
2. **产品级别选 `L1 TOA（可跑 6S 专业大气校正）`** ← 关键，之前搜不到就是因为级别与通道不匹配。
3. 框选/输入空间范围、起止日期、云量阈值，点 **检索**。
4. 结果不再走备用通道，可直接勾选下载。
5. **下载格式选 "完整产品包 / full"** 即为官方 ZIP 整包（约 1 GB/景）；`bands` 为精简波段（约 700 MB）。

## 常见问题

- **配好账号后仍提示"备用通道"**：Token 填错或 scope 没勾 M2M API，登录失败会继续降级。检查 Token 是否有效。
- **能检索但下载 403**：第 3 步的 MACHINE 权限还没批下来，等审核通过后重试。
- **图册显示"无预览"**：该景在 Planetary Computer 没有对应镜像；不影响下载，快视图缺失而已。
- **想省事不下 L1**：产品级别改选 **L2**，备用通道匿名可用、可整包下载，但 L2 已含大气校正、跳过 6S。

## 事实来源

- USGS M2M Token 申请：<https://ers.cr.usgs.gov/>（官方 ERS 门户，访问日期 2026-12-04）
- MACHINE 权限要求：USGS M2M API 文档 + 本项目 `README.md`「Landsat 下载要求」章节
- 公共镜像 L1 覆盖范围：2026-12-04 实测 Planetary Computer `landsat-c2-l1`（temporal 止于 2013-01-07，platform 仅 landsat-1~5）、AWS earth-search（无 L1 collection）
