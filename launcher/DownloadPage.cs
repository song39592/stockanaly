using System;
using System.Collections;
using System.Collections.Generic;
using System.Drawing;
using System.Globalization;
using System.Threading;
using System.Windows.Forms;
using System.Web.Script.Serialization;

namespace StockPool
{
    /// <summary>
    /// 历史数据下载（原生内嵌标签页）：驱动后端 /api/history/download/*。
    /// 遍历编排（worker 池 / 限速 / 断点续传 / 失败重试）都在后端，
    /// 这里只负责下发参数、轮询进度、做暂停 / 继续 / 重试失败项的控制，
    /// 因此关掉窗口甚至重启后端都不会让任务丢——重新打开点「继续」即可。
    /// </summary>
    internal sealed partial class MainForm
    {
        private const string DlApi = "http://127.0.0.1:8000/api/history/download";
        private const string HistApi = "http://127.0.0.1:8000/api/history";
        private const string SysApi = "http://127.0.0.1:8000/api/system";

        private int _dlTabIndex = -1;
        private ComboBox _dlYear;         // 起始年份（只精确到年，统一按该年 1 月 1 日）
        private Label _dlHint;
        private Label _dlModeNote;        // 当前下载模式 + 起始年份到底起什么作用
        private CheckBox _dlReference;
        private ProgressBar _dlBar;
        private Label _dlStatus;
        private Label _dlCount;
        private Label _dlRange;         // 本次请求下载的时间段
        private Label _dlWeekly;        // 周度修订回收任务进度（后台自动，单独显示一行）
        private Button _dlBtnStart, _dlBtnToggle, _dlBtnRetry, _dlBtnCancel;
        private CheckBox _dlAuto, _dlIdle, _dlIncremental;
        private Label _dlAutoNote;
        private GroupBox _dlLockupGroup;         // 锁仓系数区块（有日K数据才显示）
        private Label _dlLockupNote;
        private Button _dlLockupBtn;
        private GroupBox _dlFinancialGroup;      // PIT 财报区块（只读状态 + 显式刷新）
        private Label _dlFinancialNote;
        private Button _dlFinancialBtn;
        private bool _dlSettingsLoading;          // 程序回填控件值时抑制保存事件
        private GroupBox _dlIndexGroup;          // 基准指数区块（回测基准对比用，独立表 index_bars）
        private Label _dlIndexNote;
        private Button _dlIndexBtn;
        private string _dlAutoIndicesFor = "";   // 已自动带过指数的 bars 任务 id（防重复触发）
        private bool _dlFilling;            // 下载页控件回填中（不算用户操作：不保存、不改模式）
        private string _dlCoverBegin = "";  // 库里已覆盖的起点（多数票），用于判断「要不要补更早历史」
        private GroupBox _dlTdxGroup;             // 本地通达信区块（配置有效才显示）
        private Label _dlTdxNote;
        private Button _dlTdxBtn;
        private System.Windows.Forms.Timer _dlTimer;
        private string _dlTaskId = "";
        private string _dlLastStatus = "";
        private int _dlRound;                 // 本轮请求编号：上一轮的慢回调不再覆盖本轮
        private int _dlHintRound, _dlSettingsRound, _dlLockupRound, _dlFinancialRound;
        private bool _dlSavingSettings, _dlRefreshing, _dlCommandBusy;

        /// <summary>历史数据下载：① 范围与参数 → ② 控制与进度。</summary>
        private Panel BuildDownloadPage()
        {
            var p = NewPage("历史数据下载");
            _dlTabIndex = _tabPages.Count - 1;

            var stack = Stack();

            var title = Lbl("⬇ 历史数据下载");
            title.Font = new Font("Microsoft YaHei UI", 14f, FontStyle.Bold);
            title.Margin = new Padding(0, 0, 0, 2);
            AddRow(stack, Row(title));

            var sub = Mute(Lbl("按代码逐只遍历下载完整历史日K（可带复权因子 / 除权明细）。"
                + "后端 worker 池并发 + 限速，支持暂停 / 继续 / 重试失败项；任务存在库里，重启后端后可继续。"));
            sub.AutoSize = false;
            sub.Width = 760;
            sub.Height = 36;
            AddRow(stack, Row(sub));

            // ---- ① 下载范围与参数（范围 / 模式 / 并发 / 限速都固定，只留起始年份）----
            TableLayoutPanel b1;
            var g1 = Group("下载范围与参数", out b1);

            int thisYear = DateTime.Today.Year;
            _dlYear = new ComboBox();
            _dlYear.DropDownStyle = ComboBoxStyle.DropDownList;
            _dlYear.Width = 74;
            for (int year = thisYear; year >= 1990; year--) _dlYear.Items.Add(year.ToString());
            // 默认最近 5 年。⚠️ 这一句会触发 SelectedIndexChanged —— 必须抑制：
            // 否则**每次打开页面都会把用户存的起始年份覆盖成默认值**（改过 2020
            // 的用户一进页面就被改回 2021，还立刻存盘）。真正的回填在 DlOnEnter。
            _dlFilling = true;
            try { _dlYear.SelectedItem = (thisYear - 5).ToString(); }
            finally { _dlFilling = false; }
            _dlYear.SelectedIndexChanged += delegate
            {
                int y;
                if (!_dlFilling && _dlYear != null && int.TryParse(Convert.ToString(_dlYear.SelectedItem), out y))
                {
                    UserSettings.Current.DownloadStartYear = y;
                    UserSettings.Save();
                    // 改了起始年份 = 对「历史起点」有要求 → 起始年份只在完整下载下生效，
                    // 这里自动取消「仅补最新」，免得点了开始才发现起始年份被吞了。
                    DlApplyHistoryFill();
                    DlUpdateHint();
                }
                DlUpdateModeNote();
            };
            _dlHint = Mute(Lbl("预计：—"));
            AddRow(b1, Row(Lbl("起始年份"), _dlYear, _dlHint));

            _dlReference = Check("同时下载复权因子 / 除权明细（用于复权与审计）", true);
            AddRow(b1, Row(_dlReference));
            // 「仅补最新」默认勾选：手动下载一般只是日常追新，走增量只补库内最新日之后的
            // 新增，已有区间不重下（避免像之前把 14 天重叠窗口反复重拉，或整段重下）。
            // 要补齐更早历史 / 首次建库时再取消勾选，用完整下载（按起始年份先近后远）。
            _dlIncremental = Check("仅补最新（增量模式：只补库内最新日之后的新增，不重下已有区间）", true);
            _dlIncremental.CheckedChanged += delegate
            {
                // 勾选状态要持久化：它决定「起始年份生不生效」= 这次要不要补历史，
                // 是用户的下载意图，不该每次进页面都退回默认值。
                if (!_dlFilling)
                {
                    UserSettings.Current.DownloadIncremental = _dlIncremental.Checked;
                    UserSettings.Save();
                    DlUpdateHint();
                }
                DlUpdateModeNote();
            };
            AddRow(b1, Row(_dlIncremental));
            // 模式说明：把「起始年份在哪种模式下生效」写在脸上，避免用户以为改了却被吞。
            _dlModeNote = Mute(Lbl(""));
            _dlModeNote.AutoSize = false;
            _dlModeNote.Width = 700;
            _dlModeNote.Height = 34;
            AddRow(b1, Row(_dlModeNote));
            AddRow(b1, Row(Mute(Lbl("不勾「仅补最新」则为完整下载（先近后远）：起始年份决定历史起点，"
                + "用于首次建库或补齐更早历史；库里已覆盖的窗口会自动跳过，不重复下载。"))));
            AddRow(b1, Row(Mute(Lbl("默认最近 5 年，够 MA60 / RPS 等现有分析用；"
                + "要更长历史就选更早的年份，数据源会自动截断到上市首日。"))));
            AddRow(stack, g1);

            // ---- ② 控制与进度 ----
            TableLayoutPanel b2;
            var g2 = Group("任务控制与进度", out b2);

            _dlBtnStart = MiniBtn("开始下载", delegate { DlStart("online"); }, 100);
            // 暂停 / 继续互斥，合成一个按钮：运行时显示「暂停」，暂停后显示「继续」。
            // 原先两个按钮并排会让用户同时看到两个互斥动作，得先想清楚该点哪个。
            _dlBtnToggle = MiniBtn("暂停", delegate { DlControl(DlToggleAction()); }, 80);
            _dlBtnRetry = MiniBtn("重试失败项", delegate { DlControl("retry-failed"); }, 110);
            _dlBtnCancel = MiniBtn("取消", delegate { DlControl("cancel"); }, 80);
            AddRow(b2, Row(_dlBtnStart, _dlBtnToggle, _dlBtnRetry, _dlBtnCancel));

            _dlBar = new ProgressBar();
            _dlBar.Width = 430;
            _dlBar.Height = 20;
            _dlBar.Minimum = 0;
            _dlBar.Maximum = 1000;      // 进度保留一位小数：percent * 10
            _dlBar.Value = 0;
            AddRow(b2, Row(_dlBar));

            _dlStatus = Lbl("状态：未开始");
            AddRow(b2, Row(_dlStatus));
            _dlCount = Mute(Lbl(""));
            AddRow(b2, Row(_dlCount));
            // 请求区间：让用户随时看到「这次到底要下哪段」，不必回头翻起始年份
            _dlRange = Mute(Lbl(""));
            AddRow(b2, Row(_dlRange));
            // 周度修订回收是后台自动、无交互的任务，用户很容易忽略它正在跑而以为
            // 「自动更新没运行」——单独显示一行进度（有周任务时才显示，否则隐藏）。
            _dlWeekly = Mute(Lbl(""));
            _dlWeekly.Visible = false;
            AddRow(b2, Row(_dlWeekly));

            // ---- 后台自动化：每日自动更新 / 闲时补历史 ----
            _dlAuto = Check("每天自动更新数据", false);
            _dlAuto.Enabled = false;              // 等检测出「只缺最近 10 天」才放开
            _dlAuto.CheckedChanged += delegate { DlSaveSettings("auto_update", _dlAuto.Checked); };
            _dlIdle = Check("后台闲时下载（补完整历史）", false);
            _dlIdle.CheckedChanged += delegate { DlSaveSettings("idle_download", _dlIdle.Checked); };
            AddRow(b2, Row(_dlAuto, _dlIdle));

            _dlAutoNote = Mute(Lbl("正在检测数据完整性…"));
            _dlAutoNote.AutoSize = false;
            _dlAutoNote.Width = 700;
            _dlAutoNote.Height = 34;
            AddRow(b2, Row(_dlAutoNote));
            AddRow(b2, Row(Mute(Lbl("自动更新：每到一个固定时刻给已下载的股票补最新数据；"
                + "闲时下载：低并发接着上次没下完的股票继续补，够新了再转由自动更新维持。"
                + "两者同时只有一个在跑。"))));
            AddRow(stack, g2);

            // ---- ③ 锁仓系数（十大流通股东 → r / L）----
            // 筹码分布与筹码峰（PEAK）的衰减都要用它做锁仓修正。数据**按季度披露**，
            // 取数走东财（慢、限流），所以落盘成库、按报告期判新鲜；
            // 这里只报覆盖情况 + 给一个补采入口，真正的取数在后台任务里。
            TableLayoutPanel b3;
            var g3 = Group("锁仓系数（十大流通股东）", out b3);
            _dlLockupNote = Mute(Lbl("正在检测锁仓系数覆盖…"));
            _dlLockupNote.AutoSize = false;
            _dlLockupNote.Width = 700;
            _dlLockupNote.Height = 34;
            AddRow(b3, Row(_dlLockupNote));
            _dlLockupBtn = MiniBtn("补采锁仓系数", delegate { DlStartLockup(); }, 130);
            AddRow(b3, Row(_dlLockupBtn));
            AddRow(b3, Row(Mute(Lbl("只补「十大流通股东 → 锁仓系数」，不打日K；已是最新报告期的股票"
                + "不会重复请求。勾选「每天自动更新数据」后，新季报出齐会自动补采。"))));
            _dlLockupGroup = g3;
            AddRow(stack, g3);

            // ---- ③b PIT 财报（利润表 + 首次公告日；与锁仓卡同样只看覆盖状态）----
            // 卡片只显示本地落盘覆盖情况；点刷新走同一个下载任务队列和主进度条。
            TableLayoutPanel b3f;
            var g3f = Group("PIT 财报数据（利润表 · 公告日对齐）", out b3f);
            _dlFinancialNote = Mute(Lbl("正在检测财报覆盖…"));
            _dlFinancialNote.AutoSize = false;
            _dlFinancialNote.Width = 700;
            _dlFinancialNote.Height = 46;
            AddRow(b3f, Row(_dlFinancialNote));
            _dlFinancialBtn = MiniBtn("刷新财报数据", delegate { DlStartFinancial(); }, 150);
            AddRow(b3f, Row(_dlFinancialBtn));
            AddRow(b3f, Row(Mute(Lbl("不随「开始下载」自动拉取：点本按钮在主进度条上拉取其余在市股票的"
                + "利润表与公告日期，报告期与日K同一起始年份（只留公告日 ≥ 起始日的报告）；"
                + "4 线程，可暂停/继续/重试失败项，已成功的自动跳过。"
                + "声明 financial 的策略在缺档时会中止。"))));
            _dlFinancialGroup = g3f;
            AddRow(stack, g3f);

            // ---- ④ 基准指数（回测基准对比用；独立表 index_bars，不进股票池）----
            TableLayoutPanel b3i;
            var g3i = Group("基准指数（回测基准对比用）", out b3i);
            _dlIndexNote = Mute(Lbl("正在检测指数覆盖…"));
            _dlIndexNote.AutoSize = false;
            _dlIndexNote.Width = 700;
            _dlIndexNote.Height = 46;
            AddRow(b3i, Row(_dlIndexNote));
            _dlIndexBtn = MiniBtn("下载/更新基准指数", delegate { DlStartIndices(); }, 168);
            AddRow(b3i, Row(_dlIndexBtn));
            AddRow(b3i, Row(Mute(Lbl("点「开始下载」时会自动把基准指数一起更新，也可单独点本按钮。"
                + "指数走独立库 index_bars，不进个股日K表、也不进回测池；"
                + "首次下载拉全历史，之后只补最新交易日。"))));
            _dlIndexGroup = g3i;
            AddRow(stack, g3i);

            // ---- ⑤ 本地通达信（配置了该目录才会显示）----
            TableLayoutPanel b4;
            var g4 = Group("同步通达信历史数据（本地）", out b4);
            _dlTdxNote = Mute(Lbl("未检测到通达信目录：到「设置」页配置后出现本功能"));
            _dlTdxNote.AutoSize = false;
            _dlTdxNote.Width = 700;
            _dlTdxNote.Height = 88;         // 最多 5 行（最新日 / 起点 / 缺口提示）
            AddRow(b4, Row(_dlTdxNote));
            _dlTdxBtn = MiniBtn("同步通达信历史数据", delegate { DlStart("tdx"); }, 176);
            AddRow(b4, Row(_dlTdxBtn));
            AddRow(b4, Row(Mute(Lbl("只读本机 .day 文件（秒级、完全不联网），本机有几年的日线就同步几年。"
                + "本地数据没有换手率（缺流通股本），会保留库里已有的值。"))));
            g4.Visible = false;                  // 等检测到通达信目录再显示
            _dlTdxGroup = g4;
            AddRow(stack, g4);

            p.Controls.Add(stack);
            DlUpdateModeNote();
            DlUpdateHint();
            DlRenderButtons("", 0);
            return p;
        }

        /// <summary>界面只选到「年」，统一按该年 1 月 1 日作为起始日。</summary>
        private string DlStartDate()
        {
            // 以**下拉框**为准（它是界面上的唯一真相），设置文件只作回填来源 ——
            // 之前是「设置文件覆盖下拉框」，两者一旦不同步就按下拉框的旧值走。
            int year = 0;
            if (_dlYear != null) int.TryParse(Convert.ToString(_dlYear.SelectedItem), out year);
            if (year < 1990)
                year = UserSettings.Current.DownloadStartYear ?? (DateTime.Today.Year - 5);
            return year.ToString("0000") + "-01-01";
        }

        /// <summary>
        /// 用户选的起始年份是否要求「补更早历史」。
        /// 判据两条，缺一不可：
        /// ① 起始年份是**用户显式选过**的（`DownloadStartYear` 有值）——默认值
        ///    「最近 5 年」只是「够用」的粗略提示，不是精确要求；否则默认 5 年
        ///    与库里已覆盖 5 年多的起点一比，每次下载都会被判成「要补历史」。
        /// ② 该年份早于库里已覆盖的起点（真的还有更早历史没下）。
        /// </summary>
        private bool DlNeedsHistoryFill()
        {
            if (!UserSettings.Current.DownloadStartYear.HasValue) return false;
            // 覆盖情况未知（还没取到 cover_begin）时**不擅自改**用户的模式，只靠说明提示。
            if (string.IsNullOrEmpty(_dlCoverBegin)) return false;
            return string.CompareOrdinal(DlStartDate(), _dlCoverBegin) < 0;
        }

        /// <summary>
        /// 起始年份要求补更早历史时自动切到完整下载。
        /// 原因：起始年份**只在完整下载下生效**（增量模式按定义只补库内最新日之后的新增），
        /// 不切的话用户改完年份点开始，跑的还是「只补最近」——起始年份被静默吞掉。
        /// 用户**明确**勾了「仅补最新」时不动他的选择。
        /// </summary>
        private void DlApplyHistoryFill()
        {
            if (_dlFilling || _dlIncremental == null || !_dlIncremental.Checked) return;
            if (UserSettings.Current.DownloadIncremental == true) return;   // 用户明确只要增量
            if (!DlNeedsHistoryFill()) return;
            _dlIncremental.Checked = false;      // 触发 CheckedChanged → 持久化 + 刷新说明
        }

        /// <summary>把「当前模式 + 起始年份到底起什么作用」写清楚（避免用户以为起始年份被吞了）。</summary>
        private void DlUpdateModeNote()
        {
            if (_dlModeNote == null) return;
            string start = DlStartDate();
            if (_dlIncremental != null && _dlIncremental.Checked)
            {
                _dlModeNote.Text = string.Format(
                    "当前：仅补最新 —— 只追库内最新日之后的新增交易日，不下载更早历史；"
                    + "起始年份 {0} 在此模式下不生效（要补 {0} 起的历史请取消勾选）。",
                    start.Substring(0, 4));
            }
            else
            {
                _dlModeNote.Text = string.Format(
                    "当前：完整下载（先近后远）—— 起始年份 {0} 决定历史起点，"
                    + "会补齐库里还缺的更早历史；已足量的整只跳过，近期段带 14 天重叠回拉。", start);
            }
        }

        /// <summary>拉一次 /universe，把「多少只 · 多大 · 磁盘可用多少」显示出来。</summary>
        private void DlUpdateHint()
        {
            if (_dlHint == null) return;
            // 容量预估随模式与起始年份变化：增量模式不传 start_date（按库内最新日算）
            string estMode = (_dlIncremental != null && _dlIncremental.Checked) ? "incremental" : "full";
            string query = "?scope=all&mode=" + estMode + "&source=online"
                + (estMode == "full" ? "&start_date=" + Uri.EscapeDataString(DlStartDate()) : "");
            _dlHint.Text = "预计：计算中…";
            int round = ++_dlHintRound;
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    // 超时给足 90s：后端冷启动取全市场代码清单实测要 27~36 秒
                    // （akshare 翻 18 页），按 30s 探会被误判成「预估失败」。
                    if (!Probe(DlApi + "/universe" + query, 90000, out resp))
                    {
                        Ui(delegate { if (round == _dlHintRound) _dlHint.Text = "预估失败，请检查后端后刷新"; });
                        return;
                    }
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    Ui(delegate { if (round == _dlHintRound) DlRenderHint(root); });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        private void DlRenderHint(Dictionary<string, object> root)
        {
            int count = J.Int(J.GetFrom(root, "count"));
            double est = J.Num(J.GetFrom(root, "estimated_bytes"));
            double free = J.Num(J.GetFrom(root, "free_bytes"));
            bool ok = true;
            try { ok = Convert.ToBoolean(J.GetFrom(root, "disk_ok")); }
            catch { }
            _dlHint.Text = string.Format("预计 {0} 只 · 约 {1} · 磁盘可用 {2}{3}",
                count, DlFmtBytes(est), free < 0 ? "未知" : DlFmtBytes(free),
                ok ? "" : "　⚠ 空间可能不足");
        }

        private static string DlFmtBytes(double size)
        {
            string[] units = { "B", "KB", "MB", "GB", "TB" };
            double value = size;
            foreach (var unit in units)
            {
                if (value < 1024 || unit == "TB") return string.Format("{0:0.0} {1}", value, unit);
                value /= 1024;
            }
            return string.Format("{0:0.0} TB", value);
        }

        // ---------------------------------------------------------------- 启动

        private void DlStart(string source)
        {
            if (_dlCommandBusy) return;
            if (_dlLastStatus == "running" || _dlLastStatus == "queued")
            {
                Msg("已有任务正在下载，请先暂停");
                return;
            }
            // 范围 / 并发 / 限速都不再暴露给界面：范围固定全市场，并发与限速用后端默认值（4 / 4）。
            // 模式由「仅补最新」勾选框决定：勾选=增量（只补新增、不重下已有区间）；不勾=完整下载（补历史）。
            // 起始年份早于已覆盖起点时在这里再判一次（覆盖情况可能是改年份之后才取到的），
            // 否则用户点了开始才发现起始年份被静默吞掉。
            DlApplyHistoryFill();
            var body = new Dictionary<string, object>();
            body["scope"] = "all";
            body["source"] = source;
            if (_dlIncremental != null && _dlIncremental.Checked)
            {
                body["mode"] = "incremental";   // 起点由库内最新日决定，不传 start_date
            }
            else
            {
                body["mode"] = "full";
                body["start_date"] = DlStartDate();
            }
            body["with_reference"] = _dlReference.Checked;
            string json = new JavaScriptSerializer().Serialize(body);

            _dlBtnStart.Enabled = false;
            _dlCommandBusy = true;
            ++_dlRound;
            if (_dlTdxBtn != null) _dlTdxBtn.Enabled = false;
            _dlStatus.Text = "状态：正在启动…（全市场范围要先取一次 A 股代码清单，可能十几秒）";

            var th = new Thread(delegate()
            {
                string resp;
                // 全市场范围要先拉代码清单，超时给足 2 分钟
                if (!PostJson(DlApi + "/start", json, 120000, out resp))
                {
                    var err = JsonValue(resp, "detail");
                    if (string.IsNullOrEmpty(err)) err = resp;
                    Ui(delegate { _dlCommandBusy = false; Msg("未确认启动结果：" + err); DlPickLatestTask(); DlRenderButtons(_dlLastStatus, 0); });
                    return;
                }
                var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                Ui(delegate { _dlCommandBusy = false; DlRenderTask(root); });
            });
            th.IsBackground = true;
            th.Start();
        }

        // ---------------------------------------------------------------- 控制

        /// <summary>合并按钮按下时该发什么动作：已暂停就继续，否则就暂停。</summary>
        private string DlToggleAction()
        {
            return _dlLastStatus == "paused" ? "resume" : "pause";
        }

        private void DlControl(string action)
        {
            if (_dlCommandBusy) return;
            if (string.IsNullOrEmpty(_dlTaskId)) { Msg("还没有下载任务，请先点「开始下载」"); return; }
            string id = _dlTaskId;
            _dlCommandBusy = true;
            ++_dlRound;
            DlRenderButtons(_dlLastStatus, 0);
            var th = new Thread(delegate()
            {
                string resp;
                if (!PostJson(DlApi + "/" + id + "/" + action, "{}", 15000, out resp))
                {
                    var err = JsonValue(resp, "detail");
                    if (string.IsNullOrEmpty(err)) err = resp;
                    Ui(delegate { _dlCommandBusy = false; Msg("操作失败：" + err); DlRefresh(); });
                    return;
                }
                var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                Ui(delegate { _dlCommandBusy = false; DlRenderTask(root); });
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>进入本页且有任务时，立刻拉一次进度并接着轮询。</summary>
        private void DlOnEnter()
        {
            if (_dlYear != null)
            {
                int sy = UserSettings.Current.DownloadStartYear ?? (DateTime.Today.Year - 5);
                // 回填不算用户操作：既不保存（否则把默认值写回设置），
                // 也不触发「改年份 → 自动切完整下载」。
                _dlFilling = true;
                try
                {
                    _dlYear.SelectedItem = sy.ToString();
                    if (_dlYear.SelectedIndex < 0) _dlYear.SelectedItem = (DateTime.Today.Year - 5).ToString();
                    // 「仅补最新」的勾选状态也要回填：它决定「起始年份生不生效」，
                    // 属于用户的下载意图（上次选了完整下载，这次进来仍是完整下载）。
                    // null = 从未显式选过 → 默认增量（起始年份若被显式改早，会自动切完整）。
                    if (_dlIncremental != null)
                        _dlIncremental.Checked = UserSettings.Current.DownloadIncremental ?? true;
                }
                finally { _dlFilling = false; }
            }
            DlUpdateModeNote();
            DlUpdateHint();
            DlLoadAutoState(false);
            DlLoadLockupState(false);
            DlLoadFinancialState(false);
            DlLoadIndexState();
            DlRefreshTdx();
            DlPickLatestTask();
        }

        // ------------------------------------------------- 锁仓系数（覆盖状态 + 补采）

        /// <summary>拉一次 /lockup/state：报告期、已最新 / 待补采只数、上次写入时间。</summary>
        private void DlLoadLockupState(bool refresh)
        {
            if (_dlLockupNote == null) return;
            int round = ++_dlLockupRound;
            string query = "/lockup/state" + (refresh ? "?refresh=true" : "");
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    if (!Probe(DlApi + query, 20000, out resp)) return;
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    Ui(delegate { if (round == _dlLockupRound) DlRenderLockup(root); });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        private void DlRenderLockup(Dictionary<string, object> root)
        {
            if (_dlLockupNote == null || _dlLockupBtn == null) return;
            var map = J.Map(J.GetFrom(root, "lockup"));
            if (map == null) return;
            int total = J.Int(J.GetFrom(map, "total"));
            if (total == 0)
            {
                // 锁仓系数只在「有日K才算得出换手率」的票上有意义
                _dlLockupNote.Text = "库里还没有日K数据：先下载历史行情，锁仓系数才有意义。";
                _dlLockupBtn.Enabled = false;
                return;
            }
            int fresh = J.Int(J.GetFrom(map, "fresh"));
            int stale = J.Int(J.GetFrom(map, "stale"));
            int missing = J.Int(J.GetFrom(map, "missing"));
            string expected = Convert.ToString(J.GetFrom(map, "expected") ?? "");
            string updated = Convert.ToString(J.GetFrom(map, "updated_at") ?? "");
            _dlLockupBtn.Enabled = _dlLastStatus != "running" && _dlLastStatus != "queued";
            string when = updated.Length >= 16 ? updated.Substring(0, 16).Replace('T', ' ') : updated;
            _dlLockupNote.Text = string.Format(
                "报告期 {0}：已最新 {1} / {2} 只，待补采 {3} 只（其中从未采集 {4} 只）{5}",
                expected, fresh, total, stale + missing, missing,
                when.Length > 0 ? "　上次更新 " + when : "");
        }

        /// <summary>补采锁仓系数：走同一个 /start，只是 kind=lockup（只取股东数据，不打日K）。</summary>
        private void DlStartLockup()
        {
            if (_dlCommandBusy) return;
            if (_dlLastStatus == "running" || _dlLastStatus == "queued")
            {
                Msg("已有任务正在运行，请先暂停或等它结束");
                return;
            }
            var body = new Dictionary<string, object>();
            body["scope"] = "all";
            body["kind"] = "lockup";
            body["mode"] = "incremental";
            body["concurrency"] = 4;
            body["rate_limit"] = 3.0;          // 与日K同一档限速：东财接口限流更严
            body["with_reference"] = false;
            string json = new JavaScriptSerializer().Serialize(body);

            if (_dlLockupBtn != null) _dlLockupBtn.Enabled = false;
            _dlCommandBusy = true;
            ++_dlRound;
            _dlStatus.Text = "状态：正在启动锁仓系数补采…";
            var th = new Thread(delegate()
            {
                string resp;
                // 队列是按「库里已下载日线的股票」过滤出来的，不用先拉 A 股清单，很快
                if (!PostJson(DlApi + "/start", json, 60000, out resp))
                {
                    var err = JsonValue(resp, "detail");
                    if (string.IsNullOrEmpty(err)) err = resp;
                    Ui(delegate
                    {
                        _dlCommandBusy = false;
                        if (_dlLockupBtn != null) _dlLockupBtn.Enabled = true;
                        Msg("启动失败：" + err);
                        DlRenderButtons(_dlLastStatus, 0);
                    });
                    return;
                }
                var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                Ui(delegate
                {
                    _dlCommandBusy = false;
                    if (_dlLockupBtn != null) _dlLockupBtn.Enabled = true;
                    DlRenderTask(root);
                });
            });
            th.IsBackground = true;
            th.Start();
        }

        // ------------------------------------------------- PIT 财报（覆盖状态 + 显式刷新）

        /// <summary>拉一次 /api/system/financial/status（只读本地库，零联网）。</summary>
        private void DlLoadFinancialState(bool refresh)
        {
            if (_dlFinancialNote == null) return;
            int round = ++_dlFinancialRound;
            var th = new Thread(delegate()
            {
                string resp;
                if (!Probe(SysApi + "/financial/status", 10000, out resp)) return;
                try
                {
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    Ui(delegate { if (round == _dlFinancialRound) DlRenderFinancial(root); });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        private void DlRenderFinancial(Dictionary<string, object> root)
        {
            if (_dlFinancialNote == null || _dlFinancialBtn == null) return;
            int rows = J.Int(J.GetFrom(root, "rows"));
            int codes = J.Int(J.GetFrom(root, "codes"));
            int synced = J.Int(J.GetFrom(root, "synced_codes"));
            int failed = J.Int(J.GetFrom(root, "failed_codes"));
            int errCodes = J.Int(J.GetFrom(root, "error_codes"));
            string updated = Convert.ToString(J.GetFrom(root, "last_fetched_at") ?? "");
            string when = updated.Length >= 16 ? updated.Substring(0, 16).Replace('T', ' ') : updated;
            if (rows == 0)
            {
                _dlFinancialNote.Text = "财报库为空：点「刷新财报数据」显式拉取利润表与公告日期；"
                    + "声明 financial 的策略在数据补齐前会中止。";
                return;
            }
            int total = J.Int(J.GetFrom(root, "total_codes"));
            _dlFinancialNote.Text = string.Format(
                "已落盘 {0} 行 / {1} 只（已成功 {2}/{3} 只、失败 {4} 只、有错误记录 {5} 只）{6}",
                rows, codes, synced, total > 0 ? total : synced, failed, errCodes,
                when.Length > 0 ? "　上次更新 " + when : "");
        }

        /// <summary>刷新 PIT 财报：走同一个 /start，只是 kind=financial（进度显示在主进度条上）。</summary>
        private void DlStartFinancial()
        {
            if (_dlCommandBusy) return;
            if (_dlLastStatus == "running" || _dlLastStatus == "queued")
            {
                Msg("已有任务正在运行，请先暂停或等它结束");
                return;
            }
            var body = new Dictionary<string, object>();
            body["scope"] = "all";
            body["kind"] = "financial";
            body["mode"] = "incremental";
            body["start_date"] = DlStartDate();   // 与「开始下载」基础数据同一起始年份
            body["concurrency"] = 4;
            body["rate_limit"] = 4.0;
            body["with_reference"] = false;
            string json = new JavaScriptSerializer().Serialize(body);

            if (_dlFinancialBtn != null) _dlFinancialBtn.Enabled = false;
            _dlCommandBusy = true;
            ++_dlRound;
            _dlStatus.Text = "状态：正在启动 PIT 财报刷新…";
            var th = new Thread(delegate()
            {
                string resp;
                // 清单取本地 stock_meta，不联网取代码表，启动很快
                if (!PostJson(DlApi + "/start", json, 60000, out resp))
                {
                    var err = JsonValue(resp, "detail");
                    if (string.IsNullOrEmpty(err)) err = resp;
                    Ui(delegate
                    {
                        _dlCommandBusy = false;
                        if (_dlFinancialBtn != null) _dlFinancialBtn.Enabled = true;
                        Msg("启动失败：" + err);
                        DlRenderButtons(_dlLastStatus, 0);
                    });
                    return;
                }
                var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                Ui(delegate
                {
                    _dlCommandBusy = false;
                    DlRenderTask(root);
                });
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>下载/更新基准指数：走同一个 /start，只是 kind=indices（清单由后端给出）。</summary>
        private void DlStartIndices()
        {
            if (_dlCommandBusy) return;
            if (_dlLastStatus == "running" || _dlLastStatus == "queued")
            {
                Msg("已有任务正在运行，请先暂停或等它结束");
                return;
            }
            var body = new Dictionary<string, object>();
            body["scope"] = "all";          // 路由层只收 all|pool；真正的清单由后端 kind=indices 决定
            body["kind"] = "indices";
            body["concurrency"] = 4;
            body["rate_limit"] = 4.0;
            string json = new JavaScriptSerializer().Serialize(body);

            if (_dlIndexBtn != null) _dlIndexBtn.Enabled = false;
            _dlCommandBusy = true;
            ++_dlRound;
            _dlStatus.Text = "状态：正在启动基准指数下载…";
            var th = new Thread(delegate()
            {
                string resp;
                // 指数清单来自后端常量，不用拉 A 股清单，很快
                if (!PostJson(DlApi + "/start", json, 60000, out resp))
                {
                    var err = JsonValue(resp, "detail");
                    if (string.IsNullOrEmpty(err)) err = resp;
                    Ui(delegate
                    {
                        _dlCommandBusy = false;
                        if (_dlIndexBtn != null) _dlIndexBtn.Enabled = true;
                        Msg("启动失败：" + err);
                        DlRenderButtons(_dlLastStatus, 0);
                    });
                    return;
                }
                var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                Ui(delegate
                {
                    _dlCommandBusy = false;
                    if (_dlIndexBtn != null) _dlIndexBtn.Enabled = true;
                    DlRenderTask(root);
                });
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>拉一次 /api/history/indices：本地已落盘多少条、清单共多少条。</summary>
        private void DlLoadIndexState()
        {
            if (_dlIndexNote == null) return;
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    if (!Probe(HistApi + "/indices", 20000, out resp)) return;
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    var items = J.GetFrom(root, "items") as ArrayList;
                    Ui(delegate
                    {
                        if (items == null)
                        {
                            _dlIndexNote.Text = "指数清单暂时取不到（后端未就绪？）。";
                            return;
                        }
                        int available = 0;
                        foreach (var item in items)
                        {
                            var row = item as Dictionary<string, object>;
                            if (row == null) continue;
                            bool ok = false;
                            try { ok = Convert.ToBoolean(J.GetFrom(row, "available")); }
                            catch { }
                            if (ok) available++;
                        }
                        _dlIndexNote.Text = string.Format(
                            "清单 {0} 条基准指数，本地已落盘 {1} 条{2}",
                            items.Count, available,
                            available < items.Count
                                ? "；未落盘的首次下载会拉全历史。"
                                : "；全部已落盘，点按钮只补最新交易日。");
                    });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        // ------------------------------------------------- 本地通达信

        /// <summary>查询本机通达信目录是否可用；可用才显示「同步通达信历史数据」。</summary>
        private void DlRefreshTdx()
        {
            if (_dlTdxGroup == null) return;
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    // coverage=true 会做一次全扫覆盖度统计（冷盘 1~10 秒，后端有 5 分钟缓存）
                    if (!Probe(DlApi + "/tdx/status?coverage=true", 60000, out resp)) return;
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    Ui(delegate { DlRenderTdx(root); });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        private void DlRenderTdx(Dictionary<string, object> root)
        {
            if (_dlTdxGroup == null || _dlTdxNote == null || _dlTdxBtn == null) return;
            bool valid = false;
            try { valid = Convert.ToBoolean(J.GetFrom(root, "valid")); }
            catch { }
            if (!valid)
            {
                _dlTdxGroup.Visible = false;
                return;
            }
            int codes = J.Int(J.GetFrom(root, "codes"));
            var cover = J.GetFrom(root, "coverage") as Dictionary<string, object>;
            var lines = new List<string>();
            lines.Add(string.Format("本机通达信：{0} 只 A 股", codes));
            if (cover != null)
            {
                var latest = Convert.ToString(J.GetFrom(cover, "latest") ?? "");
                var lastMode = Convert.ToString(J.GetFrom(cover, "last_mode") ?? "");
                var firstMode = Convert.ToString(J.GetFrom(cover, "first_mode") ?? "");
                // ⚠️「最新日」必须用**众数**（last_mode），不能用最大日期（latest）：
                // 通达信刚下载完日线时，常有「只有 1 只更新到今天、绝大多数停在昨天」
                // 的情况 —— 用 latest 会显示「最新 11-10（0.0% 的股票到这一天，
                // 5588 只更早）」，既难看又完全误导。
                string day = lastMode.Length > 0 ? lastMode : latest;
                if (day.Length > 0)
                {
                    double ratio = J.Num(J.GetFrom(cover, "last_ratio"));
                    int stale = J.Int(J.GetFrom(cover, "stale_vs_mode"));
                    int ahead = J.Int(J.GetFrom(cover, "newer_count"));
                    string tail2 = ahead > 0
                        ? "；另有 " + ahead + " 只已更新到 " + latest
                        : "";
                    lines.Add(string.Format("日线最新 {0}（{1} 的股票到这一天，{2} 只因停牌/退市更早{3}）",
                        day, DlPct(ratio), stale, tail2));
                }
                if (firstMode.Length > 0)
                {
                    int newStocks = J.Int(J.GetFrom(cover, "new_count"));
                    lines.Add(string.Format("历史起点 多数票 {0}（另有 {1} 只新股按上市日起算）",
                        firstMode, newStocks));
                }
                int gap = J.Int(J.GetFrom(cover, "gap_trade_days"));
                var dbLatest = Convert.ToString(J.GetFrom(cover, "db_latest") ?? "");
                if (gap > 0)
                {
                    lines.Add(string.Format("⚠ 本机通达信止于 {0}，库里已到 {1}（差 {2} 个交易日）",
                        day, dbLatest, gap));
                    lines.Add("本地 .day 里就没有这几天，通达信同步补不了 —— 只能靠在线源补齐");
                }
                else if (latest.Length > 0)
                {
                    lines.Add("✓ 本机数据与库里最新一致，没有缺口");
                }
            }
            else
            {
                var sample = Convert.ToString(J.GetFrom(root, "sample") ?? "");
                lines.Add(string.Format("数据覆盖 {0}。", sample));
                lines.Add("同步只读取本地文件（秒级、不联网），不补更早的历史。");
            }
            _dlTdxNote.Text = string.Join(Environment.NewLine, lines.ToArray());
            _dlTdxGroup.Visible = true;
        }

        /// <summary>比例转百分比文本（0.9973 → "99.7%"），固定小数点与 culture。</summary>
        private static string DlPct(double ratio)
        {
            if (ratio <= 0) return "0%";
            if (ratio > 1) ratio = 1;
            return (ratio * 100).ToString("0.0", CultureInfo.InvariantCulture) + "%";
        }

        // ------------------------------------------------- 后台自动化（开关状态）

        /// <summary>拉一次 /auto-state：既有开关的当前值，也有是否允许勾选。</summary>
        private void DlLoadAutoState(bool refresh)
        {
            if (_dlAuto == null) return;
            int round = ++_dlSettingsRound;
            string query = "/auto-state" + (refresh ? "?refresh=true" : "");
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    if (!Probe(DlApi + query, 30000, out resp)) return;
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    Ui(delegate { if (round == _dlSettingsRound && !_dlSavingSettings) DlRenderAutoState(root); });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        private void DlRenderAutoState(Dictionary<string, object> root)
        {
            int downloaded = J.Int(J.GetFrom(root, "downloaded"));
            bool eligible = false;
            try { eligible = Convert.ToBoolean(J.GetFrom(root, "eligible")); }
            catch { }

            _dlSettingsLoading = true;            // 回填控件不算用户操作，别触发保存
            try
            {
                try { _dlAuto.Checked = Convert.ToBoolean(J.GetFrom(root, "auto_update")); }
                catch { }
                try { _dlIdle.Checked = Convert.ToBoolean(J.GetFrom(root, "idle_download")); }
                catch { }
                _dlAuto.Enabled = eligible || _dlAuto.Checked;
                _dlIdle.Enabled = true;
            }
            finally { _dlSettingsLoading = false; }

            // 只报「当前覆盖的周期」：两端都是多数股票的中位位置，
            // 不会被某一只 2005 年上市的老票把起点拉到 2005 而误报「覆盖 20 年」。
            string coverBegin = Convert.ToString(J.GetFrom(root, "cover_begin") ?? "");
            string coverEnd = Convert.ToString(J.GetFrom(root, "cover_end") ?? "");
            // 记下覆盖起点：用户把起始年份改到它之前时，说明「有更早历史要补」，
            // 下载页据此自动切到完整下载（起始年份只在完整下载下生效）。
            _dlCoverBegin = coverBegin;
            // 覆盖情况此刻才拿到 → 补判一次（进页面时还拿不到）。
            DlApplyHistoryFill();
            DlUpdateModeNote();
            if (downloaded == 0) _dlAutoNote.Text = "库里还没有日K数据：先「开始下载」一次。";
            else if (coverBegin.Length > 0 && coverEnd.Length > 0)
                _dlAutoNote.Text = string.Format("当前覆盖：{0} ~ {1}（多数股票）　已下载 {2} 只", coverBegin, coverEnd, downloaded);
            else _dlAutoNote.Text = string.Format("已下载 {0} 只。", downloaded);
            if (!eligible) _dlAutoNote.Text += " 自动更新暂不可开启：请先补齐过期历史；已开启的仍可关闭。";
        }

        /// <summary>保存后台开关；服务端会即时生效（不等下一个轮询周期）。</summary>
        private void DlSaveSettings(string key, bool value)
        {
            if (_dlSettingsLoading || _dlSavingSettings || _dlAuto == null || _dlIdle == null) return;

            var body = new Dictionary<string, object>();
            body[key] = value;
            _dlSavingSettings = true;
            ++_dlSettingsRound;
            _dlAuto.Enabled = _dlIdle.Enabled = false;
            string json = new JavaScriptSerializer().Serialize(body);
            _dlAutoNote.Text = "正在保存…";

            var th = new Thread(delegate()
            {
                string resp;
                if (!PostJson(DlApi + "/settings", json, 20000, out resp))
                {
                    var err = JsonValue(resp, "detail");
                    Ui(delegate
                    {
                        _dlSavingSettings = false;
                        _dlAuto.Enabled = _dlIdle.Enabled = true;
                        Msg("设置未生效：" + (string.IsNullOrEmpty(err) ? resp : err));
                        DlLoadAutoState(true);           // 回读真实状态
                    });
                    return;
                }
                Ui(delegate
                {
                    _dlSavingSettings = false;
                    _dlAuto.Enabled = _dlIdle.Enabled = true;
                    var result = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    var warning = Convert.ToString(J.GetFrom(J.GetFrom(result, "settings"), "scheduling_warning") ?? "");
                    if (warning.Length > 0) Msg(warning);
                    DlLoadAutoState(true);
                    if (_dlAuto.Checked || _dlIdle.Checked) DlPickLatestTask();
                });
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>把界面切到刚由后台自动发起的那个任务，方便看进度。</summary>
        private void DlPickLatestTask()
        {
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    if (!Probe(DlApi + "/list", 10000, out resp)) return;
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    var tasks = J.GetFrom(root, "tasks") as ArrayList;
                    if (tasks == null || tasks.Count == 0)
                    {
                        Ui(delegate { _dlTaskId = ""; _dlLastStatus = ""; DlStopPoll(); _dlBar.Value = 0;
                            _dlStatus.Text = "状态：未开始"; _dlCount.Text = ""; _dlRange.Text = ""; DlRenderButtons("", 0); });
                        return;
                    }
                    // 选要展示的任务：**正在运行 > 排队中 > 已暂停**（见 DlPickFromList 注释）。
                    var first = DlPickFromList(tasks);
                    if (first == null) return;
                    var id = Convert.ToString(J.GetFrom(first, "id") ?? "");
                    if (string.IsNullOrEmpty(id)) return;
                    Ui(delegate { _dlTaskId = id; DlRefresh(); DlStartPoll(); });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>从任务列表里挑「要展示进度的主任务」：运行中 &gt; 排队中 &gt; 已暂停。</summary>
        /// <remarks>原先把三者同等对待取「第一个匹配」；后端列表里若「已暂停」排在
        /// 「运行中」之前，就会挑中暂停任务——界面显示「已暂停」却忽略了真正占用下载通道的
        /// 运行中任务，用户点操作却被「请先结束当前运行的任务」拒绝，显得状态自相矛盾。</remarks>
        private static Dictionary<string, object> DlPickFromList(ArrayList tasks)
        {
            if (tasks == null || tasks.Count == 0) return null;
            Dictionary<string, object> pickRun = null, pickQueue = null, pickPaused = null;
            foreach (var item in tasks)
            {
                var candidate = item as Dictionary<string, object>;
                if (candidate == null) continue;
                var status = Convert.ToString(J.GetFrom(candidate, "status"));
                if (status == "running") { pickRun = candidate; break; }
                if (status == "queued" && pickQueue == null) pickQueue = candidate;
                if (status == "paused" && pickPaused == null) pickPaused = candidate;
            }
            return pickRun ?? pickQueue ?? pickPaused ?? (tasks[0] as Dictionary<string, object>);
        }

        /// <summary>周度修订回收（每周一次）是后台自动任务，UI 上最容易被忽略，
        /// 所以这里专门展示它的状态：
        ///  · 在跑 → 显示实时进度（completed/total + 百分比）；
        ///  · 已完成 → 显示「本周是否已跑过」（按 finished_at 落在本周一~周日判断）+ 上次完成时间 + 进度数字。
        /// 没有周度任务在跑时，退而显示其他占用通道的后台任务（每日自动更新 / 闲时补历史）。</summary>
        private void DlRenderWeekly(ArrayList tasks)
        {
            Dictionary<string, object> weeklyTask = null;   // 周度修订回收（任意状态，优先在跑的）
            Dictionary<string, object> bgTask = null;        // 其他后台自动任务（running/queued）

            if (tasks != null)
            {
                foreach (var item in tasks)
                {
                    var t = item as Dictionary<string, object>;
                    if (t == null) continue;
                    string status = Convert.ToString(J.GetFrom(t, "status") ?? "");
                    bool weekly = false;
                    try { weekly = Convert.ToBoolean(J.GetFrom(t, "weekly")); }
                    catch { }
                    if (weekly || J.Int(J.GetFrom(t, "overlap_days")) > 0)
                    {
                        // 周度任务可能多条，优先挑正在跑的；否则保留最新的那条
                        if (weeklyTask == null) weeklyTask = t;
                        else
                        {
                            string s0 = Convert.ToString(J.GetFrom(weeklyTask, "status") ?? "");
                            if (s0 != "running" && s0 != "queued"
                                && (status == "running" || status == "queued"))
                                weeklyTask = t;
                        }
                    }
                    else
                    {
                        string origin = Convert.ToString(J.GetFrom(t, "origin") ?? "");
                        // 主任务已在上方单独渲染进度；若它本身就是 auto/idle 任务，再当
                        // 「后台任务」显示一遍，就会出现「主任务需等它结束」这种自己等自己的
                        // 矛盾文案。挑 bgTask 时跳过当前主任务。
                        string tid = Convert.ToString(J.GetFrom(t, "id") ?? "");
                        if (!string.IsNullOrEmpty(_dlTaskId) && tid == _dlTaskId) continue;
                        if ((origin == "idle" || origin == "auto")
                            && (status == "running" || status == "queued"))
                        {
                            if (bgTask == null) bgTask = t;
                        }
                    }
                }
            }

            // 1) 优先展示周度修订回收
            if (weeklyTask != null)
            {
                _dlWeekly.Visible = true;
                string status = Convert.ToString(J.GetFrom(weeklyTask, "status") ?? "");
                int total = J.Int(J.GetFrom(weeklyTask, "total"));
                int completed = J.Int(J.GetFrom(weeklyTask, "completed"));
                double pct = J.Num(J.GetFrom(weeklyTask, "percent"));
                if (status == "running" || status == "queued")
                {
                    _dlWeekly.Text = string.Format(
                        "周度修订回收（后台自动）：下载中　{0}/{1}　进度 {2:0.0}%",
                        completed, total, pct);
                    return;
                }
                // 已完成 / 暂停 / 取消：提示「本周是否已跑过」
                string fin = Convert.ToString(J.GetFrom(weeklyTask, "finished_at") ?? "");
                DateTime finDt;
                string when;
                if (DateTime.TryParse(fin, out finDt))
                {
                    // 落在本周（周一 00:00 ~ 周日 23:59，本地时区）即视为「本周已跑过」
                    int diff = ((int)finDt.DayOfWeek - (int)DayOfWeek.Monday);
                    if (diff < 0) diff += 7;
                    DateTime monday = finDt.Date.AddDays(-diff);
                    DateTime sundayEnd = monday.AddDays(7).AddSeconds(-1);
                    when = (finDt >= monday && finDt <= sundayEnd)
                        ? "本周已跑过（完成于 " + finDt.ToString("MM-dd HH:mm") + "）"
                        : "本周尚未运行（上次完成 " + finDt.ToString("MM-dd HH:mm") + "）";
                }
                else
                {
                    when = "本周尚未运行";
                }
                _dlWeekly.Text = "周度修订回收（后台自动）：" + when
                    + string.Format("　已完成 {0}/{1}　进度 {2:0.0}%", completed, total, pct);
                return;
            }

            // 2) 无周度任务在跑，但有别的后台任务占用通道
            if (bgTask != null)
            {
                _dlWeekly.Visible = true;
                string origin = Convert.ToString(J.GetFrom(bgTask, "origin") ?? "");
                string name = origin == "idle" ? "闲时补历史" : "每日自动更新";
                string status = Convert.ToString(J.GetFrom(bgTask, "status") ?? "");
                int total = J.Int(J.GetFrom(bgTask, "total"));
                int completed = J.Int(J.GetFrom(bgTask, "completed"));
                double pct = J.Num(J.GetFrom(bgTask, "percent"));
                _dlWeekly.Text = string.Format(
                    "后台任务（{0}）：{1}　{2}/{3}　进度 {4:0.0}%　—　占用下载通道，主任务需等它结束或先暂停它",
                    name, DlStatusText(status, "", "bars"), completed, total, pct);
                return;
            }

            // 3) 都没有
            _dlWeekly.Visible = false;
            _dlWeekly.Text = "";
        }

        private void DlRefresh()
        {
            if (string.IsNullOrEmpty(_dlTaskId) || _dlRefreshing || _dlCommandBusy) return;
            _dlRefreshing = true;
            string id = _dlTaskId;
            int round = ++_dlRound;
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    // 拉整份任务列表：既能渲染当前选中的任务，也能顺带把「周度修订回收」
                    // 这类后台自动任务的进度单独显示出来（原先只看单任务，容易以为自动更新没跑）。
                    if (!Probe(DlApi + "/list", 8000, out resp))
                    {
                        Ui(delegate { _dlStatus.Text = "进度暂不可用：请检查后端后刷新"; });
                        return;
                    }
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    var tasks = J.GetFrom(root, "tasks") as ArrayList;
                    Ui(delegate
                    {
                        if (round != _dlRound || id != _dlTaskId || _dlCommandBusy) return;
                        var picked = DlPickFromList(tasks);
                        if (picked != null) DlRenderTask(new Dictionary<string, object> { { "task", picked } });
                        DlRenderWeekly(tasks);
                    });
                }
                catch { }
                finally { Ui(delegate { _dlRefreshing = false; }); }
            });
            th.IsBackground = true;
            th.Start();
        }

        private void DlStartPoll()
        {
            if (_dlTimer == null)
            {
                _dlTimer = new System.Windows.Forms.Timer();
                _dlTimer.Interval = 1500;
                _dlTimer.Tick += delegate { DlRefresh(); };
            }
            _dlTimer.Enabled = true;
        }

        private void DlStopPoll()
        {
            if (_dlTimer != null) _dlTimer.Enabled = false;
        }

        // ---------------------------------------------------------------- 渲染

        /// <summary>任务已执行时长（墙钟口径，仅供参考）：有 finished_at 就取它，否则取当前 UTC。
        /// 与库里 finished_at-created_at 同口径，含排队/暂停/重启续跑，不是纯运行时长。</summary>
        private static string DlElapsedText(Dictionary<string, object> task)
        {
            string begin = Convert.ToString(J.GetFrom(task, "created_at") ?? "");
            DateTimeOffset start;
            if (!DateTimeOffset.TryParse(begin, CultureInfo.InvariantCulture,
                    DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal, out start))
                return "";
            string fin = Convert.ToString(J.GetFrom(task, "finished_at") ?? "");
            DateTimeOffset end = DateTimeOffset.UtcNow;
            DateTimeOffset parsedEnd;
            bool finished = DateTimeOffset.TryParse(fin, CultureInfo.InvariantCulture,
                    DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal, out parsedEnd);
            if (finished) end = parsedEnd;
            TimeSpan span = end - start;
            if (span.TotalSeconds < 0 || span.TotalDays > 30) return "";
            string text = span.TotalHours >= 1
                ? string.Format("{0:0}:{1:00}:{2:00}", Math.Floor(span.TotalHours), span.Minutes, span.Seconds)
                : string.Format("{0:00}:{1:00}", span.Minutes, span.Seconds);
            return "　" + (finished ? "总耗时 " : "已用 ") + text;
        }

        private void DlRenderTask(Dictionary<string, object> root)
        {
            var task = J.Map(J.GetFrom(root, "task"));
            if (task == null) return;

            var id = Convert.ToString(J.GetFrom(task, "id") ?? "");
            if (!string.IsNullOrEmpty(id)) _dlTaskId = id;
            string status = Convert.ToString(J.GetFrom(task, "status") ?? "");
            int total = J.Int(J.GetFrom(task, "total"));
            int completed = J.Int(J.GetFrom(task, "completed"));
            int failed = J.Int(J.GetFrom(task, "failed"));
            int remaining = J.Int(J.GetFrom(task, "remaining"));
            // 进度口径：后端 percent 只算 completed+failed，而「停牌/退市」是独立计数、
            // 不进分子，于是会出现「剩余 0、进度 81%」看起来像卡住。这里把停牌/退市
            // 一并计入已处理，进度条与计数文案统一；skipped 已包含在 completed 里，不重复加。
            int suspended = J.Int(J.GetFrom(task, "suspended"));
            int handled = completed + failed + suspended;
            // 两轮任务（完整历史 = 先近后远）：股票级计数只在**两个阶段都落定**后才前进，
            // 而队列顺序是「先把所有股票的近期段跑完，再跑历史段」→ 第一轮跑完时
            // 股票级计数仍是 0，进度条会长时间停在 0.0%（看着像卡死，实测 954 只已就位
            // 仍显示「已处理 0 / 共 5580、进度 0.0%」）。真实完成度按**阶段行**算。
            int phases = J.Int(J.GetFrom(task, "phases"));
            int phaseSettled = J.Int(J.GetFrom(task, "phase_settled"));
            int phaseTotal = J.Int(J.GetFrom(task, "phase_total"));
            int phase1 = J.Int(J.GetFrom(task, "phase1_settled"));
            int phase2 = J.Int(J.GetFrom(task, "phase2_settled"));
            int currentPhase = J.Int(J.GetFrom(task, "current_phase"));
            bool twoPhase = phases > 1 && phaseTotal > 0;
            double percent = twoPhase
                ? Math.Min(100.0, phaseSettled * 100.0 / phaseTotal)
                : (total > 0
                    ? Math.Min(100.0, handled * 100.0 / total)
                    : J.Num(J.GetFrom(task, "percent")));
            _dlLastStatus = status;
            // 来源决定用词：本地通达信是「同步」（读本机文件、不联网），在线才是「下载」
            var source = Convert.ToString(J.GetFrom(J.GetFrom(task, "options"), "source") ?? "");
            // 任务类型：kind=lockup 是「只补锁仓系数」，词要与日K任务区分开，
            // 否则用户看到「下载中」会以为在拉日K。
            var kind = Convert.ToString(J.GetFrom(J.GetFrom(task, "options"), "kind") ?? "");

            int value = (int)Math.Round(percent * 10);
            _dlBar.Value = Math.Max(0, Math.Min(_dlBar.Maximum, value));
            _dlStatus.Text = "状态：" + DlStatusText(status, source, kind)
                + (string.IsNullOrEmpty(_dlTaskId) ? "" : "　任务 " + _dlTaskId);
            int skipped = J.Int(J.GetFrom(task, "skipped"));
            var extra = "";
            if (skipped > 0) extra += string.Format("　跳过 {0} 只（库里已足量）", skipped);
            if (suspended > 0) extra += string.Format("　停牌/退市 {0} 只", suspended);
            extra += DlElapsedText(task);
            _dlCount.Text = twoPhase
                ? string.Format("已处理 {0} / 共 {1} 段（{2} 轮 × {3} 只）　完成 {4} 只　失败 {5} 只　剩余 {6} 只　进度 {7:0.0}%　第 {8}/{2} 轮：近期段 {9}，历史段 {10}{11}",
                                phaseSettled, phaseTotal, phases, total, completed, failed, remaining, percent,
                                currentPhase, phase1, phase2, extra)
                : string.Format("已处理 {0} / 共 {1}　完成 {2}　失败 {3}　剩余 {4}　进度 {5:0.0}%{6}",
                                          handled, total, completed, failed, remaining, percent, extra);
            // 请求区间：后端按 mode 给出（增量模式不给下界，如实显示「仅补最近」）。
            // 这是**用户请求的范围**，不是每只股票真正要下的区间：后端会按库内已有数据
            // 只补缺口（更早段补 [起始日, 库内最早-1]，近期段补 [库内最新-重叠, 今天]），
            // 所以必须加说明，否则会被误读成「已有 2021~2026 还要从 2020 重下一遍」。
            string reqBegin = Convert.ToString(J.GetFrom(task, "requested_begin") ?? "");
            string reqEnd = Convert.ToString(J.GetFrom(task, "requested_end") ?? "");
            // 「无新增可补」等说明：库里最新日已追到应有交易日时，后端不再编区间
            // （起点=最新日+1 会大于终点=应有交易日，是起止颠倒的假区间）。
            string reqNote = Convert.ToString(J.GetFrom(task, "requested_note") ?? "");
            // 增量任务区间是「各票窗口的并集」：终点=应有交易日（今天未收盘时=上一交易日）；
            // 起点取决于类型——每日纯增量=最早那只的库内最新日+1（只补新增）；
            // 周度修订回收=最新日-overlap_days。起点>终点说明「已无新增可补」，后端改给说明文案。
            bool reqIncremental = J.Int(J.GetFrom(task, "requested_incremental")) == 1;
            int reqOverlap = J.Int(J.GetFrom(task, "overlap_days"));   // >0 即周度修订回收任务
            if (kind == "lockup")
            {
                // 锁仓补采没有时间窗：范围是「股票」，新鲜度看报告期
                _dlRange.Text = (status == "running" || status == "queued" || status == "paused")
                    ? "本次请求：锁仓系数补采（按报告期过滤，已是最新的股票不入队）"
                    : "";
            }
            else if (kind == "financial")
            {
                // 财报窗口与日 K 起始年份一致，按公告日裁剪（含窗口前期末、窗口内公告）
                var finOptions = J.Map(J.GetFrom(task, "options"));
                string finBegin = finOptions != null && finOptions.ContainsKey("start_date")
                    ? Convert.ToString(finOptions["start_date"]) : "";
                _dlRange.Text = (status == "running" || status == "queued" || status == "paused")
                    ? "本次请求：PIT 财报刷新（公告日 ≥ " + finBegin
                        + "，与日K起始年份一致；已成功的股票不入队）"
                    : "";
            }
            else if (kind == "indices")
            {
                // 指数由 sync_index 自己判增量，没有统一时间窗
                _dlRange.Text = (status == "running" || status == "queued" || status == "paused")
                    ? "本次请求：基准指数日K（首次拉全历史，已落盘只补最新；不进个股池）"
                    : "";
            }
            else
            {
                _dlRange.Text = (status == "running" || status == "queued" || status == "paused")
                    ? (reqBegin.Length > 0 && reqEnd.Length > 0
                        ? "本次请求区间：" + reqBegin + " ~ " + reqEnd
                            + (reqOverlap > 0
                                ? "（周度修订回收：逐票回拉库内最新日之前 " + reqOverlap + " 天，兜回数据源事后修订）"
                                : (reqIncremental
                                    ? "（增量：逐票只补库内最新日之后的新增，已最新则跳过）"
                                    : "（按库内缺口增量补齐，已有区间不重下）"))
                        : (reqNote.Length > 0
                            ? "本次请求区间：" + reqNote
                            : "本次请求区间：增量（仅补最近）"))
                    : "";
            }
            if (status == "completed" && failed > 0) _dlStatus.Text += "（部分失败，可点「重试失败项」）";

            DlRenderButtons(status, failed);
            if (status == "completed" || status == "cancelled")
            {
                DlStopPoll();
                // 跑完一轮后重算「是否只缺最近 10 天」——可能刚好攒够资格开启自动更新
                DlLoadAutoState(true);
                // 锁仓系数补采跑完时，覆盖情况要立刻刷新（否则卡片还显示旧的「待补采」）
                if (kind == "lockup") DlLoadLockupState(true);
                if (kind == "financial") DlLoadFinancialState(true);
                if (kind == "indices") DlLoadIndexState();
                // 个股下载跑完后自动把基准指数一起更新 —— 这才是「下载时列表一起下载」。
                // 用任务 id 去重：轮询会反复进入这里，不能每次都起一个指数任务。
                if (status == "completed" && kind == "bars" && _dlAutoIndicesFor != _dlTaskId)
                {
                    _dlAutoIndicesFor = _dlTaskId;
                    DlStartIndices();
                }
            }
            else DlStartPoll();
        }

        /// <summary>按钮可用性跟着任务状态走，避免点到无效操作。</summary>
        private void DlRenderButtons(string status, int failed)
        {
            bool active = status == "running" || status == "queued";
            bool terminal = status == "completed" || status == "cancelled";
            _dlBtnStart.Enabled = !active && status != "paused";
            // 合并按钮：文案跟着当前状态走，点了才发对应动作
            _dlBtnToggle.Text = status == "paused" ? "继续" : "暂停";
            _dlBtnToggle.Enabled = active || status == "paused";
            _dlBtnRetry.Enabled = failed > 0 && terminal;
            _dlBtnCancel.Enabled = active || status == "paused";
            if (_dlTdxBtn != null) _dlTdxBtn.Enabled = !active && status != "paused";
            if (_dlLockupBtn != null) _dlLockupBtn.Enabled = !active && status != "paused";
            if (_dlFinancialBtn != null) _dlFinancialBtn.Enabled = !active && status != "paused";
            if (_dlIndexBtn != null) _dlIndexBtn.Enabled = !active && status != "paused";
            if (string.IsNullOrEmpty(status) && failed == 0) _dlBtnStart.Enabled = true;
            if (_dlCommandBusy)
            {
                _dlBtnStart.Enabled = _dlBtnToggle.Enabled = _dlBtnRetry.Enabled = _dlBtnCancel.Enabled = false;
                if (_dlTdxBtn != null) _dlTdxBtn.Enabled = false;
                if (_dlLockupBtn != null) _dlLockupBtn.Enabled = false;
                if (_dlFinancialBtn != null) _dlFinancialBtn.Enabled = false;
                if (_dlIndexBtn != null) _dlIndexBtn.Enabled = false;
            }
        }

        /// <summary>
        /// 状态文案按数据来源与任务类型区分：本地通达信是「本地同步」，
        /// kind=lockup 是「补采锁仓系数」、kind=indices 是「同步基准指数」，在线日K才是「下载」。
        /// </summary>
        private static string DlStatusText(string status, string source, string kind)
        {
            if (kind == "lockup")
            {
                switch (status)
                {
                    case "queued": return "排队中（补采锁仓系数）";
                    case "running": return "补采锁仓系数中（联网取十大流通股东）";
                    case "paused": return "已暂停（补采锁仓系数）";
                    case "completed": return "锁仓系数补采完成";
                    case "cancelled": return "已取消（补采锁仓系数）";
                    default: return string.IsNullOrEmpty(status) ? "未开始" : status;
                }
            }
            if (kind == "financial")
            {
                switch (status)
                {
                    case "queued": return "排队中（PIT 财报刷新）";
                    case "running": return "刷新 PIT 财报中（联网取利润表与公告日）";
                    case "paused": return "已暂停（PIT 财报）";
                    case "completed": return "PIT 财报刷新完成";
                    case "cancelled": return "已取消（PIT 财报）";
                    default: return string.IsNullOrEmpty(status) ? "未开始" : status;
                }
            }
            if (kind == "indices")
            {
                switch (status)
                {
                    case "queued": return "排队中（同步基准指数）";
                    case "running": return "同步基准指数中（联网）";
                    case "paused": return "已暂停（基准指数）";
                    case "completed": return "基准指数同步完成";
                    case "cancelled": return "已取消（基准指数）";
                    default: return string.IsNullOrEmpty(status) ? "未开始" : status;
                }
            }
            bool tdx = source == "tdx";
            switch (status)
            {
                case "queued": return tdx ? "排队中（本地同步）" : "排队中";
                case "running": return tdx ? "本地同步中（读本机文件，不联网）" : "下载中（联网）";
                case "paused": return "已暂停";
                case "completed": return tdx ? "同步完成" : "下载完成";
                case "cancelled": return "已取消";
                default: return string.IsNullOrEmpty(status) ? "未开始" : status;
            }
        }

        // ---- 取值小工具：JSON 反序列化出来都是 object，统一做安全转换 ----

    }
}
