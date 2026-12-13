#region 说明
// 股票池追踪系统 · 原生 Windows 启动器（WinForms，不加载任何 HTML）
//
// 职责：
//   1) 内嵌拉起 FastAPI 后端（:8000）与 dsh AI 服务（:3080），不再依赖 .bat；
//   2) 一个窗口装下所有页（运行日志 / 设置 / 服务控制台 / 各业务页），
//      业务网页用 Edge/Chrome 应用模式开成独立窗口（没有地址栏、没有标签页），重复点只切到最前；
//   3) 托盘常驻、状态灯轮询、退出时收尾子进程。
//
// 编译：见 launcher\build_exe.bat（调用系统自带 csc.exe，离线、无第三方依赖）
//
// 兼容性：代码按 C# 4 语法编写（不用 ?. / $"" / => 等新语法），
//         以便在任意版本的 .NET Framework csc 上都能编译通过。
#endregion

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using System.Web.Script.Serialization;
using Microsoft.Win32;

namespace StockPool
{
    internal static class Program
    {
        [STAThread]
        private static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.ThreadException += delegate(object s, ThreadExceptionEventArgs e)
            {
                MessageBox.Show(e.Exception.Message, "启动器异常", MessageBoxButtons.OK, MessageBoxIcon.Error);
            };
            Application.Run(new MainForm());
        }

        /// <summary>stderr 行分级：显式 INFO:/WARNING:/ERROR: 与 tqdm 进度条（含 \d+%| 或 it/s）降级为普通日志，
        /// 其余（Traceback/Exception 等）才标 [err]。</summary>
        internal static string TagStderrLine(string line)
        {
            if (string.IsNullOrEmpty(line)) return line;
            if (line.Contains("INFO:") || line.Contains("WARNING:") || line.Contains("ERROR:"))
                return line;
            if (System.Text.RegularExpressions.Regex.IsMatch(line, @"\d+%\|")
                || line.Contains("it/s"))
                return line;
            return "[err] " + line;
        }
    }

    /// <summary>日志条目（按来源分组，便于切换查看）。</summary>
    internal sealed class LogEntry
    {
        public string Tag;
        public string Text;
    }

    /// <summary>一个被管理的子进程（后端 / AI 服务）。</summary>
    internal sealed class ServiceItem
    {
        public string Name;
        public string Exe;
        public string Args;
        public string WorkDir;
        public string HealthUrl;
        public Process Proc;
        public bool Owned;      // 是否由本程序拉起（外部已运行时为 false，不抢占、不误杀）
        public bool Starting;
        // 后端 stdout 看到 "Uvicorn running on" 后置位；启动器按它决定何时开始 /health 轮询。
        // 直接抢在监听最初几毫秒探活，Windows Proactor 的 accept 偶发 WinError 64 并关闭监听 socket。
        public volatile bool ListenBannerSeen;

        public bool Alive
        {
            get
            {
                try { return Proc != null && !Proc.HasExited; }
                catch { return false; }
            }
        }

        public void Start(Action<string> log)
        {
            try
            {
                Starting = true;
                ListenBannerSeen = false;
                var psi = new ProcessStartInfo();
                psi.FileName = Exe;
                psi.Arguments = Args;
                psi.WorkingDirectory = WorkDir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                psi.StandardOutputEncoding = Encoding.UTF8;
                psi.StandardErrorEncoding = Encoding.UTF8;
                psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
                psi.EnvironmentVariables["PYTHONUTF8"] = "1";

                var p = new Process();
                p.StartInfo = psi;
                p.EnableRaisingEvents = true;
                p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (e.Data == null) return;
                    if (!ListenBannerSeen && e.Data.IndexOf("Uvicorn running on", StringComparison.OrdinalIgnoreCase) >= 0)
                        ListenBannerSeen = true;
                    if (log != null) log(e.Data);
                };
                p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (e.Data != null && log != null) log(Program.TagStderrLine(e.Data));
                };
                p.Exited += delegate(object s, EventArgs e)
                {
                    Starting = false;
                    if (log != null) log(Name + " 进程已退出");
                };
                p.Start();
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                Proc = p;
                Owned = true;
            }
            catch (Exception ex)
            {
                Starting = false;
                if (log != null) log("启动失败：" + ex.Message);
                throw;
            }
        }

        public void Stop(Action<string> log)
        {
            Starting = false;
            if (Proc == null) return;
            if (!Owned) { Proc = null; return; }
            try
            {
                if (!Proc.HasExited)
                {
                    Proc.Kill();
                    Proc.WaitForExit(5000);
                }
            }
            catch (Exception ex)
            {
                if (log != null) log("停止 " + Name + " 时出错：" + ex.Message);
            }
            finally
            {
                try { Proc.Close(); } catch { }
                Proc = null;
                Owned = false;
            }
        }
    }

    /// <summary>把网页放进「自己的窗口」：用 Edge / Chrome 的应用模式（无地址栏、无标签页），并复用已开的窗口。</summary>
    internal static class WebWindow
    {
        /// <summary>本程序打开过的页面标题，退出时按标题把窗口关掉。</summary>
        private static readonly List<string> Opened = new List<string>();

        /// <summary>打开网页：已经开着的窗口直接切到最前，不会重复开窗。</summary>
        public static void Show(string title, string url)
        {
            var hint = HintOf(url);
            var h = Find(title, hint);
            if (h != IntPtr.Zero)
            {
                Focus(h);
                return;
            }

            var exe = FindBrowser();
            if (exe == null)
            {
                // 没有 Edge/Chrome 时退回默认浏览器（会带地址栏与标签页，但至少能打开）
                try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); }
                catch (Exception ex) { MessageBox.Show("打开失败：" + ex.Message); }
                return;
            }

            var psi = new ProcessStartInfo(exe);
            psi.UseShellExecute = false;
            psi.Arguments = "--app=\"" + url + "\""
                          + " --user-data-dir=\"" + ProfileDir() + "\""
                          + " --window-size=1440,960"
                          + " --no-first-run --no-default-browser-check";
            try
            {
                Process.Start(psi);
                if (!Opened.Contains(title)) Opened.Add(title);
                // 窗口和页面标题要一两秒才出来，等一下好把新窗口切到最前
                var hwnd = Wait(title, hint, 5000);
                if (hwnd != IntPtr.Zero) Focus(hwnd);
            }
            catch (Exception ex) { MessageBox.Show("打开失败：" + ex.Message); }
        }

        /// <summary>网页用的独立 Edge/Chrome 配置目录（与用户日常浏览器隔离）。</summary>
        public static string ProfileDir()
        {
            var profile = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                "StockPoolLauncher", "webprofile");
            try { if (!Directory.Exists(profile)) Directory.CreateDirectory(profile); }
            catch { }
            return profile;
        }

        /// <summary>关闭本程序打开过的全部网页窗口。</summary>
        public static void CloseAll()
        {
            for (int i = 0; i < Opened.Count; i++)
            {
                var h = Find(Opened[i], null);
                if (h == IntPtr.Zero) continue;
                Win32.PostMessage(h, Win32.WM_CLOSE, IntPtr.Zero, IntPtr.Zero);
            }
            Opened.Clear();
        }

        public static string FindBrowser()
        {
            var pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
            var pf86 = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
            var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            var paths = new string[]
            {
                Path.Combine(pf, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(pf86, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(local, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(pf, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(pf86, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(local, @"Google\Chrome\Application\chrome.exe")
            };
            foreach (var f in paths) if (File.Exists(f)) return f;

            var keys = new string[]
            {
                @"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe",
                @"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
            };
            foreach (var k in keys)
            {
                var v = RegPath(Registry.LocalMachine, k);
                if (v == null) v = RegPath(Registry.CurrentUser, k);
                if (v != null && File.Exists(v)) return v;
            }
            return null;
        }

        private static string RegPath(RegistryKey root, string sub)
        {
            try
            {
                using (var k = root.OpenSubKey(sub))
                {
                    if (k == null) return null;
                    var v = k.GetValue("") as string;
                    return string.IsNullOrEmpty(v) ? null : v.Trim('"');
                }
            }
            catch { return null; }
        }

        /// <summary>在 Edge / Chrome 的窗口里找页面已经打开的那个窗口。</summary>
        private static IntPtr Find(string title, string hint)
        {
            var list = Win32.ListChromeWindows();
            for (int i = 0; i < list.Count; i++)
            {
                var t = Win32.Title(list[i]);
                if (t.Length == 0) continue;
                if (t.IndexOf(title, StringComparison.OrdinalIgnoreCase) >= 0) return list[i];
                if (!string.IsNullOrEmpty(hint)
                    && t.IndexOf(hint, StringComparison.OrdinalIgnoreCase) >= 0) return list[i];
            }
            return IntPtr.Zero;
        }

        /// <summary>等新窗口出现（页面标题可能要等页面加载完才有）。</summary>
        private static IntPtr Wait(string title, string hint, int timeoutMs)
        {
            var deadline = Environment.TickCount + timeoutMs;
            while (Environment.TickCount < deadline)
            {
                var h = Find(title, hint);
                if (h != IntPtr.Zero) return h;
                Application.DoEvents();   // 等窗口期间别把界面卡住
                Thread.Sleep(150);
            }
            return IntPtr.Zero;
        }

        /// <summary>从 URL 里取页面文件名：标题还没设置好时靠它认窗口。</summary>
        private static string HintOf(string url)
        {
            var s = url;
            int q = s.IndexOf('?');
            if (q >= 0) s = s.Substring(0, q);
            int p = s.LastIndexOf('/');
            return p >= 0 ? s.Substring(p + 1) : s;
        }

        /// <summary>把窗口切到最前（最小化时先还原）。</summary>
        private static void Focus(IntPtr h)
        {
            try
            {
                if (h == IntPtr.Zero) return;
                if (Win32.IsIconic(h)) Win32.ShowWindow(h, Win32.SW_RESTORE);
                Win32.SetForegroundWindow(h);
            }
            catch { }
        }
    }

    /// <summary>网页窗口用到的 Win32 调用（找窗口、置前、关闭），统一收在这里。</summary>
    internal static class Win32
    {
        public const int SW_RESTORE = 9;
        public const uint WM_CLOSE = 0x0010;

        [DllImport("user32.dll")]
        private static extern bool EnumWindows(EnumProc cb, IntPtr lParam);

        [DllImport("user32.dll", EntryPoint = "GetWindowTextLengthW")]
        private static extern int GetWindowTextLength32(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, EntryPoint = "GetWindowTextW")]
        private static extern int GetWindowText32(IntPtr hWnd, StringBuilder text, int count);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, EntryPoint = "GetClassNameW")]
        private static extern int GetClassName32(IntPtr hWnd, StringBuilder text, int count);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);



        private delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);

        public static string Title(IntPtr hWnd)
        {
            try
            {
                int n = GetWindowTextLength32(hWnd);
                if (n <= 0) return "";
                var sb = new StringBuilder(n + 2);
                GetWindowText32(hWnd, sb, sb.Capacity);
                return sb.ToString();
            }
            catch { return ""; }
        }

        public static string ClassName(IntPtr hWnd)
        {
            try
            {
                var sb = new StringBuilder(256);
                GetClassName32(hWnd, sb, sb.Capacity);
                return sb.ToString();
            }
            catch { return ""; }
        }

        /// <summary>当前所有 Edge / Chrome 的顶层窗口（Chromium 的窗口类名固定）。</summary>
        public static List<IntPtr> ListChromeWindows()
        {
            var list = new List<IntPtr>();
            try
            {
                EnumWindows(delegate(IntPtr h, IntPtr p)
                {
                    if (ClassName(h) == "Chrome_WidgetWin_1") list.Add(h);
                    return true;
                }, IntPtr.Zero);
            }
            catch { }
            return list;
        }
    }

    internal sealed partial class MainForm : Form
    {
        private const string AppTitle = "股票池追踪系统";
        private const string RunKey = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Run";

        private readonly string _root;
        private readonly string _settingsPath;
        private string _cfgChipFormula = null;      // 记忆：上次选择的筹码公式 id（null = 后端默认）
        private string _cfgMainIndicator = null;    // 记忆：上次主图指标 id
        private string _cfgSubIndicator = null;     // 记忆：上次副图指标 id
        private readonly List<LogEntry> _logs = new List<LogEntry>();

        private readonly List<Button> _tabBtns = new List<Button>();
        private readonly List<Panel> _tabPages = new List<Panel>();
        private readonly FlowLayoutPanel _tabBar;
        private readonly Panel _tabBody;
        private int _tabIndex;
        private readonly Label _lbBackendDot;
        private readonly Label _lbAiDot;

        // ---- 启动遮罩（后端拉起前的加载界面）----
        private BootOverlay _bootOverlay;
        private volatile bool _bootRunning;              // 启动流程是否还在跑
        private int _systemTabIndex = -1;                // 系统页的页签下标
        private SubTabStrip _systemStrip;                // 系统页的二级标签（服务 / 日志 / 设置）
        private const int SysLogSubIndex = 1;            // 系统页 → 日志


        private RichTextBox _logBox;
        private ComboBox _logSource;
        private Label _lbBackendState;
        private Label _lbAiState;
        private Label _lbBackendAddr;
        private Label _lbAiAddr;
        private TextBox _tbPython;
        private TextBox _tbNode;
        private string _nodeExe;      // 本机 node.exe（启动 dsh / 生成 cordis.runtime.yml 都用它）
        private TextBox _tbRoot;
        private TextBox _tbDataDir;
        private Label _lbDataDirState;
        private Button _btnSaveDataDir;
        private bool _savingDataDir;
        private bool _statusRefreshing;
        private int _dataDirRound;
        private TextBox _tbTdx;
        private Label _lbTdx;
        private Dictionary<string, object> _lastTdxStatus;
        private bool _backendWasOk;      // 后端从「未就绪」变「就绪」时补一次配置刷新
        private CheckBox _ckAutoStart;
        private CheckBox _ckMinimize;
        private CheckBox _ckStopOnExit;
        private CheckBox _ckRunOnBoot;
        private Label _lbEnvState;
        private Label _lbSecretState;
        private System.Collections.Generic.List<System.Collections.Generic.KeyValuePair<Button, string>> _appearanceSwatches
            = new System.Collections.Generic.List<System.Collections.Generic.KeyValuePair<Button, string>>();
        private Button _btnTheme;
        private bool _light;   // true = 浅色主题（网页 + 本窗口都跟着这个按钮走）
        private bool _envChecked;   // 本次运行是否已做过环境检查（自动只做一次，装失败也不重试）
        private static Font _docFont;   // RPS 页说明框的正文 / 加粗字体（缓存，换肤时复用）
        private static Font _docBold;

        // ---- 窗口自身的两套配色 ----
        private Color _cBg, _cPanel, _cText, _cSub, _cInput, _cInputText,
                      _cHead, _cHeadText, _cHeadSub, _cHeadBtn, _cHeadBtnText, _cLogBg, _cLogText;

        private ServiceItem _backend;
        private ServiceItem _dsh;
        private NotifyIcon _tray;
        private readonly System.Windows.Forms.Timer _timer;

        public MainForm()
        {
            _root = ResolveRoot();
            _settingsPath = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                "StockPoolLauncher", "settings.ini");

            Text = AppTitle;
            StartPosition = FormStartPosition.CenterScreen;
            Size = new Size(1020, 700);
            MinimumSize = new Size(880, 560);
            Font = new Font("Microsoft YaHei UI", 9f);
            KeyPreview = true;   // 让窗体能接收子控件按键，用于「键盘输入即唤出搜索框」
            BackColor = Color.FromArgb(245, 246, 248);

            // ---- 根布局：顶部状态条 + 页面区 ----
            // 只保留这一个窗口：页面直接以标签页形式装进来，不再另开「功能窗口」
            var root = new TableLayoutPanel();
            root.Dock = DockStyle.Fill;
            root.Margin = new Padding(0);
            root.Padding = new Padding(0);
            root.ColumnCount = 1;
            root.RowCount = 3;
            root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100f));
            root.RowStyles.Add(new RowStyle(SizeType.Absolute, 56f));
            root.RowStyles.Add(new RowStyle(SizeType.Absolute, 36f));
            root.RowStyles.Add(new RowStyle(SizeType.Percent, 100f));
            root.BackColor = Color.FromArgb(245, 246, 248);
            Controls.Add(root);

            // ---- 启动遮罩：后端拉起前的加载界面 ----
            // 全屏 Panel 盖在 root 之上（后加 + BringToFront）：不抢焦点、不多一个任务栏按钮，
            // 天然跟着主题换肤。启动就绪后隐藏。
            _bootOverlay = new BootOverlay(AppTitle);
            _bootOverlay.Retry += BootRetry;
            _bootOverlay.ViewLog += BootViewLog;
            Controls.Add(_bootOverlay);
            _bootOverlay.BringToFront();

            // ---- 顶部状态条：标题 + 服务状态灯（横向流式布局）----
            var head = new Panel();
            head.Dock = DockStyle.Fill;
            head.Margin = new Padding(0);
            head.BackColor = Color.FromArgb(32, 38, 48);
            head.Tag = "head";

            var headFlow = new FlowLayoutPanel();
            headFlow.Dock = DockStyle.Fill;
            headFlow.FlowDirection = FlowDirection.LeftToRight;
            headFlow.WrapContents = false;
            headFlow.Padding = new Padding(16, 14, 16, 0);
            headFlow.BackColor = Color.Transparent;
            headFlow.Margin = new Padding(0);
            head.Controls.Add(headFlow);

            var title = new Label();
            title.Text = AppTitle;
            title.ForeColor = Color.White;
            title.Font = new Font("Microsoft YaHei UI", 13f, FontStyle.Bold);
            title.AutoSize = true;
            title.Margin = new Padding(0, 2, 40, 0);
            title.Tag = "head-title";
            headFlow.Controls.Add(title);

            _lbBackendDot = Dot(headFlow, "后端 :8000");
            _lbAiDot = Dot(headFlow, "AI 服务 :3080");

            // ---- 状态条右侧：浅色 / 深色主题（网页页面跟着这个按钮走）----
            // Dock=Right 的容器要放在 Fill 的流式布局之后添加，才会占住右侧
            var themeHost = new Panel();
            themeHost.Dock = DockStyle.Right;
            themeHost.Width = 108;
            themeHost.Padding = new Padding(0, 13, 16, 0);
            themeHost.BackColor = Color.Transparent;
            _btnTheme = new Button();
            _btnTheme.Dock = DockStyle.Fill;
            _btnTheme.Tag = "theme-btn";
            _btnTheme.Text = "主题：深色";
            _btnTheme.FlatStyle = FlatStyle.Flat;
            _btnTheme.BackColor = Color.FromArgb(58, 66, 80);
            _btnTheme.ForeColor = Color.White;
            _btnTheme.FlatAppearance.BorderSize = 0;
            _btnTheme.Font = new Font("Microsoft YaHei UI", 9.5f);
            _btnTheme.Margin = new Padding(0);
            _btnTheme.Click += delegate { ToggleTheme(); };
            themeHost.Controls.Add(_btnTheme);
            head.Controls.Add(themeHost);

            root.Controls.Add(head, 0, 0);

            // ---- 导航标签行：自己画，才能跟着浅色 / 深色一起换（原生 TabControl 不认颜色）----
            _tabBar = new FlowLayoutPanel();
            _tabBar.Dock = DockStyle.Fill;
            _tabBar.FlowDirection = FlowDirection.LeftToRight;
            _tabBar.WrapContents = false;
            _tabBar.Margin = new Padding(0);
            _tabBar.Padding = new Padding(10, 6, 0, 0);
            _tabBar.BackColor = Color.FromArgb(30, 32, 38);
            root.Controls.Add(_tabBar, 0, 1);

            _tabBody = new Panel();
            _tabBody.Dock = DockStyle.Fill;
            _tabBody.Margin = new Padding(0);
            _tabBody.BackColor = Color.FromArgb(30, 32, 38);
            root.Controls.Add(_tabBody, 0, 2);

            // 第26 项：移除「RPS 体系」说明页与「分析工具」卡片入口页（已无用）。
            // ⚠️ `BuildRpsPoolPage()` **保留** —— RPS 标注的股票池是独立功能，
            // 与被删的「RPS 体系」说明页不是一回事（副图的 RPS 指标线也仍要用）。
            BuildRpsPoolPage();           // RPS 标注的股票池（在池 / 入池 / 出池）
            BuildValuationPage();
            BuildRedBullPage();             // 红色小牛（原生内嵌：问答 + Skill 管理）
            BuildMentorLabPage();           // 大佬策略实验室（原生内嵌：资料→提炼→审核→Skill→发布）
            BuildMarketPage();
            BuildStockPage();
            BuildDownloadPage();
            BuildStrategyPage();          // 策略回测（顶层标签 + 三个二级页）
            BuildSystemPage();            // 系统（服务 / 日志 / 设置）

            // ---- 右下角隐藏输入框（代码 / 指标统一入口，逻辑见 QuickSearch.cs）----
            BuildQuickSearch();

            _timer = new System.Windows.Forms.Timer();
            _timer.Interval = 3000;
            _timer.Tick += delegate { RefreshStatus(false); };
            _timer.Start();

            UserSettings.Load();
            ApplySavedWindow();
            LoadSettings();
            InitServices();
            InitTray();

            Shown += delegate { Boot(); };
            Resize += OnResize;
            FormClosing += OnFormClosing;
        }

        // ---- 右下角隐藏搜索框：键盘输入即唤出；回车打开 / ESC 取消 / 切换界面隐藏 ----
        protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
        {
            Keys key = keyData & Keys.KeyCode;

            // ---- ESC：先让「已展开的搜索框」自己处理（取消搜索），再谈返回 ----
            // 顺序很重要：搜索框可见时 ESC 属于它，不该被「返回上一页」抢走。
            if (key == Keys.Escape)
            {
                if (_quickSearch != null && _quickSearch.Visible)
                    return base.ProcessCmdKey(ref msg, keyData);   // 交给搜索框的 KeyDown
                if (EscReturnFromStock()) return true;            // 从表格跳来 -> 原路返回
                return base.ProcessCmdKey(ref msg, keyData);
            }

            // ---- F8：个股页循环切换 K 线周期（日 → 周 → 月 → 日）----
            // 搜索框展开时不劫持（那里正在输入指标 / 代码）；仅在个股页且有已打开个股时生效。
            if (keyData == Keys.F8)
            {
                if (_quickSearch != null && _quickSearch.Visible)
                    return base.ProcessCmdKey(ref msg, keyData);
                if (_tabIndex == _stockTabIndex && _stockCurrent != null)
                {
                    StockCyclePeriod();
                    return true;
                }
            }

            // 仅当搜索框未显示、且当前焦点不在文本类控件（避免劫持已有输入框）时，用数字或字母键唤出。
            // 数字 → 快速开个股；字母 → 直接键入指标英文 id（如敲 m 再补 acd = macd）切换副图。
            // 具体唤起逻辑见 QuickSearch.cs 的 QuickSearchSummonOnKey。
            if (QuickSearchSummonOnKey(key, keyData)) return true;
            return base.ProcessCmdKey(ref msg, keyData);
        }

        #region 页面构建

        /// <summary>切换标签：只显示对应页面，并刷新标签行配色。</summary>
        private void SelectTab(int index)
        {
            if (index < 0 || index >= _tabPages.Count)
            {
                // 页签下标失配时**必须留痕**：静默 return 会表现为「点了没反应 / 没跳页」，
                // 且事后无从排查。
                Log("页面", string.Format("{0} SelectTab 越界 index={1} pages={2} cur={3}",
                    _stamp(), index, _tabPages.Count, _tabIndex));
                return;
            }
            // 第 20 项：ESC 返回点只在「表格跳转」这条路上有效。带 ESC 返回返回到本页时
            // 要清掉（见 EscReturnFromStock），而用户**手动**切到别的页签同样意味着
            // 「放弃返回意图」—— 否则他离开个股页去别处办事，回头按ESC 会被拽回来。
            if (_returnTabIndex >= 0 && index != _stockTabIndex
                && index != _returnTabIndex)
                _returnTabIndex = -1;
            HideQuickSearch();
            _tabIndex = index;
            for (int i = 0; i < _tabPages.Count; i++) _tabPages[i].Visible = (i == index);
            // ⭐ 补染（bug 修复）：顶层页只切 Visible、从不重染 —— 页内**后来才加**的控件
            // （如每次点「分析」都异步重建的指标勾选框）会永远停留在默认配色。
            // 二级页 SubTabStrip.Select 挂载时会 Skin(page)，顶层这里补齐同样的行为，
            // Skin 幂等、开销毫秒级，切页即自愈。
            Skin(_tabPages[index]);
            SkinTabs();
            if (index == _mktTabIndex) MktOnEnter();   // 进入盘面页自动拉最新数据
            if (index == _stockTabIndex) StockOnEnter();
            if (index == _stTabIndex) StOnEnter();
            if (index == _dlTabIndex) DlOnEnter();     // 进入下载页接着上次的任务刷新进度
            if (index == _rpsPoolTabIndex) RpsPoolOnEnter();   // 进入 RPS 池页拉最新快照
            if (index == _mlTabIndex) MlOnEnter();         // 进入实验室页自动拉研究对象清单
        }

        /// <summary>标签行配色：选中用卡片色 + 蓝色下划线，未选中用窗口底色。</summary>
        private void SkinTabs()
        {
            if (_tabBar != null) _tabBar.BackColor = _cBg;
            for (int i = 0; i < _tabBtns.Count; i++)
            {
                bool sel = (i == _tabIndex);
                _tabBtns[i].BackColor = sel ? _cPanel : _cBg;
                _tabBtns[i].ForeColor = sel ? _cText : _cSub;
                _tabBtns[i].FlatAppearance.MouseOverBackColor = sel ? _cPanel : _cPanel;
                _tabBtns[i].Invalidate();
            }
        }

        private Panel BuildSystemPage()
        {
            var p = NewPage("系统");
            _systemTabIndex = _tabPages.Count - 1;
            p.AutoScroll = false;   // 内容在二级页里滚动

            var root = new TableLayoutPanel();
            root.Dock = DockStyle.Fill;
            root.Margin = new Padding(0);
            root.Padding = new Padding(16, 8, 16, 12);
            root.ColumnCount = 1;
            root.RowCount = 2;
            root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100f));
            root.RowStyles.Add(new RowStyle(SizeType.AutoSize));      // 二级标签栏
            root.RowStyles.Add(new RowStyle(SizeType.Percent, 100f)); // 二级页内容
            p.Controls.Add(root);

            _systemStrip = new SubTabStrip(this, root, 0, 1, "system-subtab");
            var svc = BuildServicePanel();
            var log = BuildLogPanel();
            var set = BuildSettingsPanel();
            svc.AutoScroll = true;
            log.AutoScroll = false;   // 日志由 RichTextBox 自己滚
            set.AutoScroll = true;
            _systemStrip.Add("服务", svc);
            _systemStrip.Add("日志", log);
            _systemStrip.Add("设置", set);
            _systemStrip.Select(0);
            return p;
        }

        /// <summary>跳到系统页的日志子页（启动失败 / 遮罩「查看日志」共用）。</summary>
        private void ShowSystemLog()
        {
            if (_systemTabIndex >= 0) SelectTab(_systemTabIndex);
            if (_systemStrip != null) _systemStrip.Select(SysLogSubIndex);
            RenderLog();
        }

        private Panel BuildServicePanel()
        {
            var stack = Stack();

            TableLayoutPanel body1;
            var gb1 = Group("FastAPI 后端（127.0.0.1:8000）", out body1);
            _lbBackendState = Lbl("状态：检测中…");
            _lbBackendState.Font = new Font("Microsoft YaHei UI", 10f);
            _lbBackendAddr = Lbl("地址：http://127.0.0.1:8000");
            Mute(_lbBackendAddr);
            AddRow(body1, Row(_lbBackendState));
            AddRow(body1, Row(_lbBackendAddr));
            AddRow(body1, Row(
                MiniBtn("启动", delegate { StartBackend(true); }),
                MiniBtn("停止", delegate { StopBackend(true); }),
                MiniBtn("重启", delegate { Restart(_backend); }),
                MiniBtn("接口文档", delegate { WebWindow.Show("接口文档", "http://127.0.0.1:8000/docs"); })));
            AddRow(stack, gb1);

            TableLayoutPanel body2;
            var gb2 = Group("AI 服务 · dsh（127.0.0.1:3080）", out body2);
            _lbAiState = Lbl("状态：检测中…");
            _lbAiState.Font = new Font("Microsoft YaHei UI", 10f);
            _lbAiAddr = Lbl("地址：http://127.0.0.1:3080");
            Mute(_lbAiAddr);
            AddRow(body2, Row(_lbAiState));
            AddRow(body2, Row(_lbAiAddr));
            AddRow(body2, Row(
                MiniBtn("启动", delegate { StartDsh(true); }),
                MiniBtn("停止", delegate { StopDsh(true); }),
                MiniBtn("重启", delegate { Restart(_dsh); })));
            AddRow(stack, gb2);

            TableLayoutPanel body3;
            var gb3 = Group("常用操作", out body3);
            AddRow(body3, Row(
                MiniBtn("接口文档", delegate { WebWindow.Show("接口文档", "http://127.0.0.1:8000/docs"); }, 100),
                MiniBtn("关闭所有网页窗口", delegate { WebWindow.CloseAll(); }, 140)));
            // 第 26 项：RPS 体系 / 分析工具两个入口页已移除，原文提到的「这两个标签页」
            // 已不存在，故改为只描述当前真实存在的网页窗口入口。
            var tip = Lbl("说明：「大佬策略实验室」等入口点开是自己的窗口"
                        + "（没有地址栏、没有标签页）；重复点同一个按钮只会把已开着的窗口切到最前。");
            Mute(tip);
            tip.AutoSize = false;
            tip.Width = 720;
            tip.Height = 40;
            AddRow(body3, Row(tip));
            AddRow(stack, gb3);

            TableLayoutPanel body4;
            var gb4 = Group("启动与退出", out body4);
            _ckAutoStart = Check("打开程序时自动拉起两个服务", true);
            _ckStopOnExit = Check("退出程序时停止由本程序启动的服务", true);
            AddRow(body4, Row(_ckAutoStart));
            AddRow(body4, Row(_ckStopOnExit));
            AddRow(stack, gb4);

            return stack;
        }

        /// <summary>用独立窗口打开 frontend 下的页面（带上当前主题）。
        /// `page` 是**子目录名**：第 25 项起网页按页面分目录，页面统一叫 `index.html`。</summary>
        private void OpenWebPage(string page, string title)
        {
            var f = Path.Combine(_root, "frontend", page, "index.html");
            if (!File.Exists(f)) { Msg("未找到 frontend\\" + page + "\\index.html"); return; }
            WebWindow.Show(title, UrlWithTheme(new Uri(f).AbsoluteUri));
        }

        /// <summary>切换浅色 / 深色：窗口本身 + 网页页面（包括已经打开的窗口）一起变。</summary>
        private void ToggleTheme()
        {
            _light = !_light;
            ApplyTheme();
            SaveSettingsQuiet();
        }

        /// <summary>把当前主题写到按钮上、给窗口换肤，并写给页面：页面打开时读它，运行中定时跟随。</summary>
        private void ApplyTheme()
        {
            BuildPalette();
            if (_btnTheme != null) _btnTheme.Text = _light ? "主题：浅色" : "主题：深色";
            Skin(this);
            SkinTabs();
            if (_mktStrip != null && _mktStrip.HasTabs) _mktStrip.SkinTabs();
            if (_stockStrip != null && _stockStrip.HasTabs) _stockStrip.SkinTabs();
            if (_stStrip != null && _stStrip.HasTabs) _stStrip.SkinTabs();   // 原先漏了策略页
            if (_systemStrip != null && _systemStrip.HasTabs) _systemStrip.SkinTabs();
            if (_stockHistoryList != null) StockRenderHistoryNav();
            if (_stockRangeMap != null && _stockRangeMap.Count > 0) StockSetRangeActive();
            if (_stockAdjustMap != null && _stockAdjustMap.Count > 0) StockSetAdjustActive();
            try
            {
                var f = Path.Combine(_root, "frontend", "shared", "theme-state.js");
                File.WriteAllText(f,
                    "/* Generated by StockPoolLauncher: light/dark theme follows the launcher button. */\r\n"
                    + "window.__LAUNCHER_THEME__ = \"" + (_light ? "light" : "dark") + "\";\r\n",
                    new UTF8Encoding(false));
            }
            catch { }
        }

        /// <summary>两套配色：浅色（白底深字）/ 深色（深底浅字）。</summary>
        private void BuildPalette()
        {
            if (_light)
            {
                _cBg = Color.FromArgb(245, 246, 248);
                _cPanel = Color.White;
                _cText = Color.FromArgb(32, 34, 40);
                _cSub = Color.FromArgb(105, 112, 124);
                _cInput = Color.White;
                _cInputText = Color.FromArgb(32, 34, 40);
                _cHead = Color.White;
                _cHeadText = Color.FromArgb(28, 32, 40);
                _cHeadSub = Color.FromArgb(105, 112, 124);
                _cHeadBtn = Color.FromArgb(233, 237, 243);
                _cHeadBtnText = Color.FromArgb(28, 32, 40);
                _cLogBg = Color.White;
                _cLogText = Color.FromArgb(32, 34, 40);
            }
            else
            {
                _cBg = Color.FromArgb(30, 32, 38);
                _cPanel = Color.FromArgb(38, 41, 48);
                _cText = Color.FromArgb(224, 228, 235);
                _cSub = C.Flat;
                _cInput = Color.FromArgb(45, 49, 57);
                _cInputText = Color.FromArgb(224, 228, 235);
                _cHead = Color.FromArgb(24, 26, 32);
                _cHeadText = Color.White;
                _cHeadSub = Color.FromArgb(158, 166, 180);
                _cHeadBtn = Color.FromArgb(58, 66, 80);
                _cHeadBtnText = Color.White;
                _cLogBg = Color.FromArgb(28, 30, 36);
                _cLogText = Color.FromArgb(220, 224, 230);
            }
        }

        /// <summary>按当前配色给窗口及其所有控件上色（递归）。
        /// 自身染色与逐子递归都带容错（见循环处的说明），异常只牺牲出错控件自己。</summary>
        private void Skin(Control c)
        {
            if (c == null) return;
            try { SkinColors(c); }
            catch (Exception ex) { LogSkinFault(c, ex); }

            // ⭐ 逐子容错（bug 修复：K 线图偶发整块变白、重启才恢复）：
            // 原来整条递归一条道走到黑 —— 任何一个子控件在换肤时抛异常，
            // 排在它**后面**的兄弟控件就全漏染（图表控件变默认白底黑字，正是
            // 用户截图里那块「未换肤的白图」）。改为逐子 try/catch：
            // 出错的控件只影响自己并留下日志证据，兄弟控件照常染色。
            foreach (Control child in c.Controls)
            {
                try { Skin(child); }
                catch (Exception ex) { LogSkinFault(child, ex); }
            }
        }

        /// <summary>Skin 的染色主体（原 Skin 的 if-else 链，被 Skin 包了容错）。</summary>
        private void SkinColors(Control c)
        {
            string tag = c.Tag as string;

            if (tag == "dot")
            {
                // 状态灯的绿 / 橙 / 灰由服务状态决定，不参与换肤
            }
            else if (tag == "mkt-dir")
            {
                // 盘面页的涨跌色（红涨 / 绿跌）由页面自己设置，不参与换肤
            }
            else if (tag == "theme-btn")
            {
                c.BackColor = _cHeadBtn;
                c.ForeColor = _cHeadBtnText;
            }
            else if (tag == "head-title")
            {
                c.ForeColor = _cHeadText;
                c.BackColor = Color.Transparent;
            }
            else if (tag == "head-muted")
            {
                c.ForeColor = _cHeadSub;
                c.BackColor = Color.Transparent;
            }
            else if (tag == "head")
            {
                c.BackColor = _cHead;
            }
            else if (tag == "tabbtn")
            {
                // 标签按钮的配色由 SkinTabs 统一处理
            }
            else if (tag != null && tag.EndsWith("-subtab"))
            {
                // 二级页签栏的按钮（各 SubTabStrip 的 buttonTag 都以 "-subtab" 结尾，
                // 含页签栏里插入的动作按钮）：配色由该 strip 的 SkinTabs 统一处理。
                // 这里必须**跳过**默认按钮上色 —— 否则会先被刷成主色 Accent，
                // 动作按钮（如「开始回测」）就会变成蓝底白字，和旁边灰字页签不是一个样。
            }
            else if (tag == "tabpage")
            {
                c.BackColor = _cBg;
                c.ForeColor = _cText;
            }
            else if (tag == "kpi")
            {
                c.BackColor = _cPanel;
                c.ForeColor = _cText;
            }
            else if (tag == "stock-range")
            {
                // 范围按钮的配色由 StockSetRangeActive 控制，跳过默认按钮上色
            }
            else if (tag == "stock-adjust")
            {
                // 复权按钮（前复权 / 不复权）的配色由 StockSetAdjustActive 控制，跳过默认按钮上色
            }
            else if (tag == "stock-period")
            {
                // 周期按钮（日 / 周 / 月）的配色由 StockSetPeriodActive 控制当前周期高亮，
                // 跳过默认按钮上色 —— 否则每次 Skin（切页/换肤）会把三个按钮全刷成 Accent，多按钮同时"高亮"。
            }
            else if (tag == "boot-overlay")
            {
                // 启动遮罩：整块按主题底色，卡片 / 跑马灯由遮罩自己画
                var ov = c as BootOverlay;
                if (ov != null)
                    ov.ApplyTheme(_cBg, _cPanel, _cText, _cSub,
                        _light ? Color.FromArgb(232, 235, 240) : Color.FromArgb(56, 60, 68));
            }
            else if (tag == "boot-card")
            {
                c.BackColor = _cPanel;
            }
            else if (tag == "boot-bar")
            {
                var bar = c as BootMarquee;
                if (bar != null)
                    bar.ApplyTheme(_light ? Color.FromArgb(232, 235, 240) : Color.FromArgb(56, 60, 68), C.Accent);
            }
            else if (tag == "boot-err")
            {
                // 遮罩里的错误文案（换肤后仍要保持红色）
                c.ForeColor = C.UpErr;
                c.BackColor = Color.Transparent;
            }
            else if (c is Button)
            {
                c.BackColor = C.Accent;
                c.ForeColor = Color.White;
            }
            else if (c is WheelValueBox)
            {
                // 滚轮数值块（继承 Label，必须排在 Label 分支之前）：
                // 底色跟输入框一致（看着仍是个"格子"），但不可键入，点它弹滚轮
                var wv = (WheelValueBox)c;
                wv.ApplyTheme(_cInput, _cInputText);
            }
            else if (c is Label)
            {
                c.ForeColor = (tag == "muted") ? _cSub : _cText;
                c.BackColor = Color.Transparent;
            }
            else if (c is CheckBox)
            {
                c.ForeColor = _cText;
                c.BackColor = Color.Transparent;
            }
            else if (c is TextBox || c is ComboBox)
            {
                c.BackColor = _cInput;
                c.ForeColor = _cInputText;
            }
            else if (c is RichTextBox)
            {
                c.BackColor = _cLogBg;
                c.ForeColor = _cLogText;
                // 说明框里已插入的文字不会跟着 ForeColor 走，用新配色重写一遍
                //（第 26 项移除了 RPS 体系页，原 doc-rps 分支一并删掉）
                if (tag == "doc-ai") FillAiDoc((RichTextBox)c, (c == _mktAiBox ? _mktAiMarkdown : _stockAiMarkdown));
            }
            else if (c is ProgressBar)
            {
                // 回测进度条（第 18 项）：不设的话深色主题下会用系统默认的
                // 亮绿色块，与整页配色打架。这里只定底色，填充色由 Style 决定。
                c.BackColor = _cPanel;
                c.ForeColor = C.Accent;
            }
            else if (c is DataGridView)
            {
                var dgv = (DataGridView)c;
                dgv.EnableHeadersVisualStyles = false;
                dgv.BackgroundColor = _cBg;
                dgv.GridColor = _light ? Color.FromArgb(222, 224, 228) : Color.FromArgb(58, 62, 72);
                Color sel = C.Accent;
                // 单元格样式优先级：Cell > Row > RowsDefault > AlternatingRows > Column > DefaultCellStyle
                // 只设 DefaultCellStyle 会被上层压制，这里逐层显式设置，保证行底色跟随主题
                dgv.DefaultCellStyle.BackColor = _cPanel;
                dgv.DefaultCellStyle.ForeColor = _cText;
                dgv.DefaultCellStyle.SelectionBackColor = sel;
                dgv.DefaultCellStyle.SelectionForeColor = Color.White;
                dgv.RowsDefaultCellStyle.BackColor = _cPanel;
                dgv.RowsDefaultCellStyle.ForeColor = _cText;
                dgv.RowsDefaultCellStyle.SelectionBackColor = sel;
                dgv.RowsDefaultCellStyle.SelectionForeColor = Color.White;
                dgv.AlternatingRowsDefaultCellStyle.BackColor = _cPanel;
                dgv.AlternatingRowsDefaultCellStyle.ForeColor = _cText;
                dgv.AlternatingRowsDefaultCellStyle.SelectionBackColor = sel;
                dgv.AlternatingRowsDefaultCellStyle.SelectionForeColor = Color.White;
                dgv.RowTemplate.DefaultCellStyle.BackColor = _cPanel;
                dgv.RowTemplate.DefaultCellStyle.ForeColor = _cText;
                dgv.ColumnHeadersDefaultCellStyle.BackColor = _cBg;
                dgv.ColumnHeadersDefaultCellStyle.ForeColor = _cSub;
                dgv.ColumnHeadersDefaultCellStyle.SelectionBackColor = _cBg;
                dgv.ColumnHeadersDefaultCellStyle.SelectionForeColor = _cSub;
                foreach (DataGridViewColumn col in dgv.Columns)
                {
                    col.DefaultCellStyle.BackColor = _cPanel;
                    col.DefaultCellStyle.ForeColor = _cText;
                    col.DefaultCellStyle.SelectionBackColor = sel;
                    col.DefaultCellStyle.SelectionForeColor = Color.White;
                }
                dgv.Invalidate();
            }
            else if (c is GroupBox)
            {
                c.ForeColor = _cText;
                c.BackColor = _cPanel;
            }
            else if (c is Panel || c is TableLayoutPanel || c is FlowLayoutPanel)
            {
                // 透明容器（顶栏里的流式布局等）保持透明，跟随所在区域
                if (c.BackColor != Color.Transparent) c.BackColor = _cBg;
            }
            else
            {
                c.BackColor = _cBg;
                c.ForeColor = _cText;
            }
        }

        /// <summary>换肤单个控件失败时落日志（launcher 目录 skin_error.log）。
        /// 纯诊断用途：出现该文件即说明有控件在换肤时抛异常，内容含控件类型与堆栈。</summary>
        private static void LogSkinFault(Control c, Exception ex)
        {
            try
            {
                string path = System.IO.Path.Combine(
                    AppDomain.CurrentDomain.BaseDirectory, "skin_error.log");
                string line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss")
                    + "  " + (c == null ? "<null>" : (c.GetType().Name + " '" + SafeCtlName(c) + "' tag=" + (c.Tag == null ? "-" : c.Tag.ToString())))
                    + "  " + ex.GetType().Name + ": " + ex.Message
                    + "  @ " + (ex.StackTrace == null ? "?" : ex.StackTrace.Replace("\r\n", " | "))
                    + "\r\n";
                System.IO.File.AppendAllText(path, line);
            }
            catch (Exception) { }          // 日志失败绝不能反过来打断换肤
        }

        private static string SafeCtlName(Control c)
        {
            try { return string.IsNullOrEmpty(c.Name) ? "-" : c.Name; }
            catch (Exception) { return "-"; }
        }

        /// <summary>网页地址带上当前主题，页面一打开就是正确的颜色。</summary>
        private string UrlWithTheme(string url)
        {
            return url + (url.IndexOf('?') >= 0 ? "&" : "?") + "theme=" + (_light ? "light" : "dark");
        }

        private Panel BuildLogPanel()
        {
            var p = new Panel();
            p.Dock = DockStyle.Fill;

            _logBox = new RichTextBox();
            _logBox.Dock = DockStyle.Fill;
            _logBox.ReadOnly = true;
            _logBox.WordWrap = false;
            _logBox.BackColor = Color.FromArgb(28, 30, 36);
            _logBox.ForeColor = Color.FromArgb(220, 224, 230);
            _logBox.Font = new Font("Consolas", 9f);
            _logBox.BorderStyle = BorderStyle.None;
            p.Controls.Add(_logBox);

            var bar = new FlowLayoutPanel();
            bar.Dock = DockStyle.Top;
            bar.AutoSize = true;
            bar.AutoSizeMode = AutoSizeMode.GrowAndShrink;
            bar.WrapContents = false;
            bar.Padding = new Padding(0, 0, 0, 6);

            _logSource = new ComboBox();
            _logSource.DropDownStyle = ComboBoxStyle.DropDownList;
            _logSource.Width = 120;
            _logSource.Items.Add("全部");
            _logSource.Items.Add("后端");
            _logSource.Items.Add("AI服务");
            _logSource.Items.Add("环境");
            _logSource.Items.Add("系统");
            _logSource.SelectedIndex = 0;
            _logSource.SelectedIndexChanged += delegate { RenderLog(); };

            var lbSrc = Lbl("来源");
            lbSrc.Margin = new Padding(0, 5, 6, 0);
            _logSource.Margin = new Padding(0, 0, 12, 0);
            var bErr = MiniBtn("读取后端错误日志", delegate { ReadErrorLog(); }, 138);
            var bClear = MiniBtn("清空", delegate { _logs.Clear(); RenderLog(); }, 70);
            bar.Controls.Add(lbSrc);
            bar.Controls.Add(_logSource);
            bar.Controls.Add(bErr);
            bar.Controls.Add(bClear);
            p.Controls.Add(bar);
            return p;
        }

        private Panel BuildSettingsPanel()
        {
            var stack = Stack();

            TableLayoutPanel body;
            var gb = Group("运行环境", out body);
            _tbRoot = new TextBox();
            _tbRoot.Width = 430;
            _tbRoot.ReadOnly = true;
            _tbRoot.Text = _root;
            AddRow(body, Row(Lbl("项目根目录"), _tbRoot));

            _tbPython = new TextBox();
            _tbPython.Width = 430;
            AddRow(body, Row(Lbl("Python 路径"), _tbPython, MiniBtn("自动探测", delegate
            {
                var v = FindPython(_root);
                if (v == null) Msg("未找到 Python，可手动选择 python.exe");
                else _tbPython.Text = v;
            }, 88)));

            _tbNode = new TextBox();
            _tbNode.Width = 430;
            AddRow(body, Row(Lbl("Node 路径"), _tbNode, MiniBtn("自动探测", delegate
            {
                var v = FindNode(_root);
                if (v == null) Msg("未找到 Node，可手动选择 node.exe");
                else _tbNode.Text = v;
            }, 88)));

            _tbDataDir = new TextBox();
            _tbDataDir.Width = 430;
            AddRow(body, Row(Lbl("数据目录（stockanaly-data）"), _tbDataDir));
            _lbDataDirState = Mute(Lbl("正在读取当前与已保存的数据目录…"));
            _lbDataDirState.AutoSize = false;
            _lbDataDirState.Width = 760;
            _lbDataDirState.Height = 50;
            AddRow(body, Row(_lbDataDirState));
            _btnSaveDataDir = MiniBtn("保存目录", delegate { SaveDataDir(); }, 100);
            AddRow(body, Row(MiniBtn("浏览…", delegate
            {
                using (var dlg = new FolderBrowserDialog())
                {
                    dlg.Description = "选择 stockanaly-data 数据目录";
                    if (!string.IsNullOrEmpty(_tbDataDir.Text) && Directory.Exists(_tbDataDir.Text))
                        dlg.SelectedPath = _tbDataDir.Text;
                    if (dlg.ShowDialog(this) == DialogResult.OK)
                        _tbDataDir.Text = dlg.SelectedPath;
                }
            }, 88), _btnSaveDataDir,
                MiniBtn("重启后端生效", delegate { Restart(_backend); }, 120),
                MiniBtn("刷新", delegate { RefreshDataDir(); }, 80)));
            AddRow(body, Row(Mute(Lbl("先保存；数据不会自动搬迁，请先备份并复制后再重启后端"))));

            _tbDataDir.Text = ResolveDataDirSetting();
            RefreshDataDir();

            _tbTdx = new TextBox();
            _tbTdx.Width = 430;
            AddRow(body, Row(Lbl("通达信目录（new_tdx64）"), _tbTdx));
            _lbTdx = Mute(Lbl("未检测"));
            AddRow(body, Row(MiniBtn("浏览…", delegate
            {
                using (var dlg = new FolderBrowserDialog())
                {
                    dlg.Description = "选择通达信安装目录（里面有 vipdoc 的那个）";
                    if (!string.IsNullOrEmpty(_tbTdx.Text) && Directory.Exists(_tbTdx.Text))
                        dlg.SelectedPath = _tbTdx.Text;
                    if (dlg.ShowDialog(this) == DialogResult.OK)
                        _tbTdx.Text = dlg.SelectedPath;
                }
            }, 88), MiniBtn("保存", delegate { SaveTdxPath(); }, 80),
                MiniBtn("自动检测", delegate { DetectTdx(); }, 96),
                MiniBtn("刷新", delegate { RefreshTdx(); }, 80), _lbTdx));

            RefreshTdx();

            var lbEnvTip = Lbl("启动时自动检查环境：Python + 后端依赖（requirements.txt）是硬要求，缺了会拉起 launcher\\install_env.ps1 装一次，装不上就退出并给出错误日志。");
            Mute(lbEnvTip);
            AddRow(body, Row(lbEnvTip, MiniBtn("检查 / 修复环境", delegate
            {
                var th = new Thread(delegate()
                {
                    try
                    {
                        if (PrepareEnv(true)) Ui(delegate { Msg("环境检查通过。"); });
                    }
                    catch (Exception ex)
                    {
                        Ui(delegate { Msg("环境检查出错：" + ex.Message); });
                    }
                });
                th.IsBackground = true;
                th.Start();
            }, 120)));
            AddRow(stack, gb);

            TableLayoutPanel body2;
            var gb2 = Group("密钥配置（backend_fastapi\\.env · agent_dsh\\.env）", out body2);
            _lbEnvState = Lbl("状态：-");
            AddRow(body2, Row(MiniBtn("打开后端 .env", delegate
            {
                var f = Path.Combine(_root, "backend_fastapi", ".env");
                if (!File.Exists(f))
                {
                    var ex = Path.Combine(_root, "backend_fastapi", ".env.example");
                    if (File.Exists(ex)) File.Copy(ex, f, false);
                    else File.WriteAllText(f, "LLM_BASE_URL=\r\nLLM_API_KEY=\r\nLLM_MODEL=\r\n", Encoding.UTF8);
                }
                OpenDir(f);
            }, 130), _lbEnvState));
            AddRow(body2, Row(MiniBtn("打开小牛 .env", delegate
            {
                var f = Path.Combine(_root, "agent_dsh", ".env");
                if (!File.Exists(f))
                {
                    var ex = Path.Combine(_root, "agent_dsh", ".env.example");
                    if (File.Exists(ex)) File.Copy(ex, f, false);
                    else File.WriteAllText(f, "DEEPSEEK_API_KEY=\r\n", Encoding.UTF8);
                }
                OpenDir(f);
            }, 130), Mute(Lbl("红色小牛问答专用"))));
            UserSettings.DetectSecretStatus(_root);
            _lbSecretState = Lbl("数据加密密钥：-；LLM 密钥：-");
            Mute(_lbSecretState);
            AddRow(body2, Row(_lbSecretState,
                Mute(Lbl("标记仅记录「是否已配置」；密钥明文始终只在 .env + DPAPI 通道，绝不写进 settings.json"))));
            AddRow(stack, gb2);

            TableLayoutPanel body3;
            var gb3 = Group("行为", out body3);
            _ckMinimize = Check("点窗口最小化按钮（—）时隐藏到托盘，而不是缩到任务栏", true);
            _ckRunOnBoot = Check("开机自动启动本程序", false);
            AddRow(body3, Row(_ckMinimize));
            AddRow(body3, Row(_ckRunOnBoot));
            var lbTheme = Lbl("浅色 / 深色在窗口顶栏右侧的「主题」按钮上切换，本窗口和网页页面会一起变。");
            Mute(lbTheme);
            AddRow(body3, Row(lbTheme));
            AddRow(body3, Row(MiniBtn("保存运行环境与行为", delegate { SaveSettings(); }, 170),
                Mute(Lbl("数据目录和通达信目录请使用各自的保存按钮"))));
            AddRow(stack, gb3);

            // ---- 外观（配色自定义，存于 settings.json）----
            TableLayoutPanel bodyApp;
            var gbApp = Group("外观（配色自定义 · settings.json）", out bodyApp);
            AddRow(bodyApp, Row(Mute(Lbl("语义色可按字段名覆盖（如 Up / Down / Accent），改完即时换肤、重启保持；"
                + "删除 settings.json 回落默认配色。"))));
            AddRow(bodyApp, Row(
                ColorPickButton("Up", "涨色"),
                ColorPickButton("Down", "跌色"),
                ColorPickButton("Accent", "强调色"),
                MiniBtn("恢复默认配色", delegate
                {
                    C.ClearOverrides();
                    ApplyTheme();
                    SyncUserSettings();
                    RefreshAppearanceButtons();
                }, 110)));
            AddRow(stack, gbApp);

            return stack;
        }

        #endregion

        #region 控件小工具

        #endregion

        #region 路径与设置

        private string ResolveRoot()
        {
            var env = Environment.GetEnvironmentVariable("STOCK_POOL_ROOT");
            if (!string.IsNullOrEmpty(env) && Directory.Exists(env)) return env;
            var d = new DirectoryInfo(AppDomain.CurrentDomain.BaseDirectory);
            for (int i = 0; i < 6 && d != null; i++)
            {
                // ⚠️ 这是**项目根目录探测**：路径错了启动器就找不到整个项目，改这里要格外小心
                if (File.Exists(Path.Combine(d.FullName, "frontend", "home", "index.html"))
                    && Directory.Exists(Path.Combine(d.FullName, "backend_fastapi")))
                    return d.FullName;
                d = d.Parent;
            }
            return AppDomain.CurrentDomain.BaseDirectory;
        }

        private static string FindPython(string root)
        {
            var cands = new List<string>();
            cands.Add(Path.Combine(root, "backend_fastapi", ".venv", "Scripts", "python.exe"));
            cands.Add(Path.Combine(root, "backend_fastapi", ".venv", "python.exe"));   // 免安装 embeddable 自动装配
            cands.Add(Path.Combine(root, "backend_fastapi", "venv", "Scripts", "python.exe"));
            cands.Add(Path.Combine(root, "backend_fastapi", "venv", "python.exe"));
            var codex = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".cache", "codex-runtimes", "codex-primary-runtime", "dependencies", "python", "python.exe");
            cands.Add(codex);
            var wb = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".workbuddy", "binaries", "python");
            if (Directory.Exists(wb))
            {
                try
                {
                    foreach (var dir in Directory.GetDirectories(wb, "versions", SearchOption.AllDirectories))
                    {
                        foreach (var v in Directory.GetDirectories(dir))
                        {
                            cands.Add(Path.Combine(v, "python.exe"));
                        }
                    }
                }
                catch { }
            }
            foreach (var c in cands) if (File.Exists(c)) return c;
            var onPath = FindOnPath("python.exe");
            // Windows 应用商店的 python.exe 是占位 stub（执行时报 "Python was not found"），
            // 必须跳过，否则会误判成「已有 Python」而阻止自动安装。
            if (onPath != null && onPath.ToLowerInvariant().IndexOf("windowsapps") >= 0) return null;
            return onPath;
        }

        /// <summary>Windows 应用商店的 python.exe 是占位 stub（执行只报 "Python was not found"），
        /// 不能当作可用解释器，必须跳过。</summary>
        private static bool IsStoreStub(string path)
        {
            return !string.IsNullOrEmpty(path)
                && path.ToLowerInvariant().IndexOf("windowsapps") >= 0;
        }

        /// <summary>解析出真正可用的 Python：优先设置页里填的（且不是 store stub），
        /// 否则自动探测（优先项目自带 venv / 免安装 embeddable）。</summary>
        private string ResolvePython()
        {
            var t = _tbPython != null ? (_tbPython.Text ?? "").Trim() : "";
            if (!string.IsNullOrEmpty(t) && !IsStoreStub(t) && File.Exists(t)) return t;
            return FindPython(_root);
        }

        /// <summary>
        /// 找 node.exe。顺序：STOCK_POOL_NODE 环境变量（用户显式指定）→
        /// 项目内便携版（agent_dsh\.node，换设备时自动装的）→ 系统安装 → PATH。
        /// 便携版排在系统安装前面：它与 agent_dsh\node_modules 是同一套版本，不会版本打架。
        /// </summary>
        private static string FindNode(string root)
        {
            var envN = Environment.GetEnvironmentVariable("STOCK_POOL_NODE");
            if (!string.IsNullOrEmpty(envN) && File.Exists(envN)) return envN;
            var cands = new List<string>();
            if (!string.IsNullOrEmpty(root))
                cands.Add(Path.Combine(root, "agent_dsh", ".node", "node.exe"));
            cands.Add(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "nodejs", "node.exe"));
            var wb = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                ".workbuddy", "binaries", "node");
            if (Directory.Exists(wb))
            {
                try
                {
                    foreach (var dir in Directory.GetDirectories(wb, "versions", SearchOption.AllDirectories))
                        foreach (var v in Directory.GetDirectories(dir))
                            cands.Add(Path.Combine(v, "node.exe"));
                }
                catch { }
            }
            foreach (var c in cands) if (File.Exists(c)) return c;
            return FindOnPath("node.exe");
        }

        private static string FindOnPath(string name)
        {
            var path = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (var dir in path.Split(Path.PathSeparator))
            {
                if (string.IsNullOrEmpty(dir)) continue;
                try
                {
                    var f = Path.Combine(dir.Trim('"'), name);
                    if (File.Exists(f)) return f;
                }
                catch { }
            }
            return null;
        }

        private void LoadSettings()
        {
            string python = FindPython(_root);
            string node = FindNode(_root);
            bool auto = true, mini = true, stop = true, boot = false;
            string theme = "dark";
            string scopeMask = null;
            try
            {
                if (File.Exists(_settingsPath))
                {
                    foreach (var line in File.ReadAllLines(_settingsPath, Encoding.UTF8))
                    {
                        var kv = line.Split(new char[] { '=' }, 2);
                        if (kv.Length != 2) continue;
                        var k = kv[0].Trim();
                        var v = kv[1].Trim();
                        if (k == "python" && File.Exists(v) && !IsStoreStub(v)) python = v;
                        else if (k == "node" && File.Exists(v)) node = v;
                        else if (k == "autostart") auto = v == "1";
                        else if (k == "minimize") mini = v == "1";
                        else if (k == "stoponexit") stop = v == "1";
                        else if (k == "runonboot") boot = v == "1";
                        else if (k == "theme") theme = (v == "light" ? "light" : "dark");
                        else if (k == "scope_exclude") scopeMask = v;
                        else if (k == "chip_formula") _cfgChipFormula = v;
                        else if (k == "main_indicator") _cfgMainIndicator = v;
                        else if (k == "sub_indicator") _cfgSubIndicator = v;
                    }
                }
            }
            catch { }
            // settings.json 优先（统一的非机密偏好源）；旧 settings.ini 仅作回退
            if (!string.IsNullOrEmpty(UserSettings.Current.EnvPython)) python = UserSettings.Current.EnvPython;
            if (!string.IsNullOrEmpty(UserSettings.Current.EnvNode)) node = UserSettings.Current.EnvNode;
            theme = UserSettings.Current.Theme;
            if (_tbPython != null) _tbPython.Text = python ?? "";
            if (_tbNode != null) _tbNode.Text = node ?? "";
            if (_ckAutoStart != null) _ckAutoStart.Checked = auto;
            if (_ckMinimize != null) _ckMinimize.Checked = mini;
            if (_ckStopOnExit != null) _ckStopOnExit.Checked = stop;
            if (_ckRunOnBoot != null) _ckRunOnBoot.Checked = boot;
            if (!string.IsNullOrEmpty(scopeMask))
            {
                _stScopeMask = scopeMask;
                if (_stExChiNext != null) StApplyScopeMask(scopeMask);   // 页面已建好则立即回填筛选
            }
            _light = (theme == "light");
            // 恢复「上次打开的指标 / 筹码」选择（字段在 StockPage partial 定义，跨 partial 直接赋值；
            // 此处在 BuildStockPage 之后、用户首次打开个股之前执行，时机正确）
            if (!string.IsNullOrEmpty(_cfgChipFormula)) _stockChipFormulaId = _cfgChipFormula;
            if (!string.IsNullOrEmpty(_cfgMainIndicator)) _stockMainIndicator = _cfgMainIndicator;
            if (!string.IsNullOrEmpty(_cfgSubIndicator)) _stockSubIndicator = _cfgSubIndicator;
            ApplyTheme();
        }

        private void SaveSettings()
        {
            try
            {
                var dir = Path.GetDirectoryName(_settingsPath);
                if (!Directory.Exists(dir)) Directory.CreateDirectory(dir);
                var sb = new StringBuilder();
                sb.AppendLine("python=" + (_tbPython.Text ?? ""));
                sb.AppendLine("node=" + (_tbNode.Text ?? ""));
                sb.AppendLine("autostart=" + (_ckAutoStart.Checked ? "1" : "0"));
                sb.AppendLine("minimize=" + (_ckMinimize.Checked ? "1" : "0"));
                sb.AppendLine("stoponexit=" + (_ckStopOnExit.Checked ? "1" : "0"));
                sb.AppendLine("runonboot=" + (_ckRunOnBoot.Checked ? "1" : "0"));
                sb.AppendLine("theme=" + (_light ? "light" : "dark"));
                sb.AppendLine("scope_exclude=" + (_stScopeMask ?? ""));
                sb.AppendLine("chip_formula=" + (_cfgChipFormula ?? ""));
                sb.AppendLine("main_indicator=" + (_cfgMainIndicator ?? ""));
                sb.AppendLine("sub_indicator=" + (_cfgSubIndicator ?? ""));
                File.WriteAllText(_settingsPath, sb.ToString(), Encoding.UTF8);
                ApplyRunOnBoot(_ckRunOnBoot.Checked);
                SyncUserSettings();
                Msg("运行环境与行为已保存；Python / Node 路径在重启对应服务后生效。");
            }
            catch (Exception ex)
            {
                Msg("保存失败：" + ex.Message);
            }
        }

        private static void ApplyRunOnBoot(bool on)
        {
            try
            {
                using (var rk = Registry.CurrentUser.OpenSubKey(RunKey, true))
                {
                    if (rk == null) throw new IOException("无法打开开机启动设置");
                    if (on) rk.SetValue("StockPoolLauncher", "\"" + Application.ExecutablePath + "\"");
                    else rk.DeleteValue("StockPoolLauncher", false);
                }
            }
            catch (Exception ex) { throw new IOException("开机启动设置未生效：" + ex.Message, ex); }
        }

        /// <summary>启动器自己的状态目录（与 settings.ini 同处）。
        ///
        /// 界面状态（如最近查看的个股）放这里，**不写进行情数据目录**：
        /// 数据目录是后端的、可能被改到别的盘，界面状态跟着它跑既会污染数据目录，
        /// 改目录时还会变成孤儿文件。
        /// </summary>
        private static string LauncherStateDir()
        {
            return Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                "StockPoolLauncher");
        }

        /// <summary>本地推算 stockanaly-data 数据目录：优先读 backend_fastapi/.env 的
        /// DATA_DIR / STOCK_DATA_DIR，否则用默认 &lt;仓库上级&gt;/stockanaly-data。</summary>
        private string ResolveDataDirSetting()
        {
            foreach (var key in new string[] { "STOCK_DATA_DIR", "DATA_DIR" })
            {
                var external = Environment.GetEnvironmentVariable(key);
                if (!string.IsNullOrWhiteSpace(external)) return external.Trim();
            }
            try
            {
                var env = Path.Combine(_root, "backend_fastapi", ".env");
                if (File.Exists(env))
                {
                    string data = null, stock = null;
                    foreach (var line in File.ReadAllLines(env, Encoding.UTF8))
                    {
                        var t = line.Trim();
                        if (t.StartsWith("export ")) t = t.Substring(7).Trim();
                        var pair = t.Split(new char[] { '=' }, 2);
                        if (pair.Length != 2) continue;
                        var key = pair[0].Trim();
                        var value = pair[1].Trim();
                        if (value.StartsWith("'") && value.EndsWith("'"))
                            value = value.Substring(1, value.Length - 2).Replace("\\\\", "\\").Replace("\\'", "'");
                        else value = value.Trim('"');
                        if (key == "DATA_DIR") data = value;
                        if (key == "STOCK_DATA_DIR") stock = value;
                    }
                    if (!string.IsNullOrWhiteSpace(stock)) return stock;
                    if (!string.IsNullOrWhiteSpace(data)) return data;
                }
            }
            catch { }
            var parent = Path.GetDirectoryName(_root);
            return Path.Combine(parent ?? _root, "stockanaly-data");
        }

        /// <summary>从后端 /api/system/storage 取当前数据目录并刷新文本框（后端未运行时静默跳过）。</summary>
        private void RefreshDataDir()
        {
            int round = ++_dataDirRound;
            var original = _tbDataDir == null ? "" : _tbDataDir.Text;
            var th = new Thread(delegate()
            {
                string body;
                if (!Probe("http://127.0.0.1:8000/api/system/storage", 5000, out body))
                {
                    Ui(delegate {
                        if (round == _dataDirRound && _lbDataDirState != null)
                            _lbDataDirState.Text = "后端未运行；已保存：" + ResolveDataDirSetting()
                                + "。可直接修改并保存目录，再启动后端。";
                    });
                    return;
                }
                var root = JsonValue(body, "root");
                var configured = JsonValue(body, "configured_root") ?? root;
                if (!string.IsNullOrEmpty(root))
                    Ui(delegate {
                        if (round != _dataDirRound) return;
                        if (_tbDataDir != null && _tbDataDir.Text == original && !_savingDataDir)
                            _tbDataDir.Text = configured;
                        if (_lbDataDirState != null)
                            _lbDataDirState.Text = "当前使用：" + root + "　已保存：" + configured
                                + (string.Equals(root, configured, StringComparison.OrdinalIgnoreCase)
                                    ? "（已生效）" : "（待重启后端）");
                    });
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>把文本框里的路径 POST 给后端 /api/system/storage，写入 .env（重启后端生效）。</summary>
        private void SaveDataDir()
        {
            var path = (_tbDataDir.Text ?? "").Trim();
            var python = _tbPython.Text;
            if (string.IsNullOrEmpty(path)) { Msg("请先选择或填写数据目录"); return; }
            if (_savingDataDir) return;
            _savingDataDir = true;
            ++_dataDirRound;
            _btnSaveDataDir.Enabled = false;
            var th = new Thread(delegate()
            {
                try
                {
                    string body;
                    if (!Probe("http://127.0.0.1:8000/api/system/storage", 5000, out body))
                    {
                        var encoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(path));
                        var script = Path.Combine(_root, "backend_fastapi", "storage.py");
                        int exitCode;
                        body = RunCapture(python, "\"" + script + "\" --set-data-dir-base64 " + encoded, 15000, out exitCode);
                        var message = exitCode == 0 ? "目录已离线保存，请启动或重启后端生效。数据不会自动搬迁。"
                            : "目录保存失败：" + (JsonValue(body, "error") ?? body);
                        Ui(delegate { Msg(message); });
                        return;
                    }
                    var js = new JavaScriptSerializer();
                    var json = js.Serialize(new Dictionary<string, object> { { "data_dir", path } });
                    if (!PostJson("http://127.0.0.1:8000/api/system/storage", json, 8000, out body))
                    {
                        var err = JsonValue(body, "detail") ?? body;
                        Ui(delegate { Msg("保存失败：" + (err ?? "未知错误")); });
                        return;
                    }
                    Ui(delegate
                    {
                        Msg(JsonValue(body, "message") ?? "目录已保存，请重启后端生效。");
                    });
                }
                catch (Exception ex) { Ui(delegate { Msg("保存出错：" + ex.Message); }); }
                finally { Ui(delegate { _savingDataDir = false; _btnSaveDataDir.Enabled = true; RefreshDataDir(); }); }
            });
            th.IsBackground = true;
            th.Start();
        }

        // ---- 通达信目录（配置后，下载页才会出现「同步通达信历史数据」）----

        private const string TdxStatusUrl = "http://127.0.0.1:8000/api/history/download/tdx/status";

        /// <summary>把通达信目录写到后端设置里（后端会校验该目录是否真有日线数据）。</summary>
        private void SaveTdxPath()
        {
            var path = (_tbTdx.Text ?? "").Trim();
            var th = new Thread(delegate()
            {
                try
                {
                    string resp;
                    if (!Probe(TdxStatusUrl, 5000, out resp))
                    {
                        Ui(delegate { Msg("后端未运行，无法保存通达信目录"); });
                        return;
                    }
                    var json = new JavaScriptSerializer().Serialize(
                        new Dictionary<string, object> { { "tdx_path", path } });
                    if (!PostJson("http://127.0.0.1:8000/api/history/download/settings",
                                  json, 15000, out resp))
                    {
                        var err = JsonValue(resp, "detail");
                        Ui(delegate { Msg("保存失败：" + (string.IsNullOrEmpty(err) ? resp : err)); });
                        return;
                    }
                    Ui(delegate { Msg("已保存通达信目录"); RefreshTdx(); });
                }
                catch (Exception ex) { Ui(delegate { Msg("保存出错：" + ex.Message); }); }
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>拉一次后端的通达信检测结果，填入路径框并给出「可用 / 未配置」提示。</summary>
        private void RefreshTdx()
        {
            var th = new Thread(delegate()
            {
                string resp;
                try
                {
                    if (!Probe(TdxStatusUrl, 10000, out resp)) return;
                    var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(resp);
                    Ui(delegate
                    {
                        if (_tbTdx == null || _lbTdx == null) return;
                        _lastTdxStatus = root;
                        var configured = Convert.ToString(J.Get(root, "configured") ?? "");
                        var auto = Convert.ToString(J.Get(root, "auto_detected") ?? "");
                        bool valid = false;
                        try { valid = Convert.ToBoolean(J.Get(root, "valid")); }
                        catch { }
                        int codes = 0;
                        try { codes = Convert.ToInt32(J.Get(root, "codes")); }
                        catch { }
                        var sample = Convert.ToString(J.Get(root, "sample") ?? "");
                        if (_tbTdx.Text.Length == 0) _tbTdx.Text = configured.Length > 0 ? configured : auto;
                        if (valid) _lbTdx.Text = string.Format("可用：{0} 只，{1}", codes, sample);
                        else if (auto.Length > 0) _lbTdx.Text = "未配置（检测到 " + auto + "）";
                        else _lbTdx.Text = "未配置，也没检测到通达信";
                        DlRefreshTdx();          // 让下载页同步显示 / 隐藏本地同步入口
                    });
                }
                catch { }
            });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>用后端自动检测到的路径填入并保存。</summary>
        private void DetectTdx()
        {
            if (_lastTdxStatus == null) { RefreshTdx(); return; }
            var auto = Convert.ToString(J.Get(_lastTdxStatus, "auto_detected") ?? "");
            if (string.IsNullOrEmpty(auto)) { Msg("本机没有检测到通达信目录，请手动浏览选择"); return; }
            _tbTdx.Text = auto;
            SaveTdxPath();
        }

        #endregion

        #region 环境与依赖检查

        /// <summary>一次环境检查的结果：Problems 是硬伤（后端起不来），Warnings 只影响可选功能。</summary>
        private sealed class EnvCheck
        {
            public string Python;
            public string Version;
            /// <summary>没找到 node（AI 服务起不来；属可选功能，后端与网页不受影响）。</summary>
            public bool NodeMissing;
            public List<string> Problems = new List<string>();
            public List<string> Warnings = new List<string>();

            public bool Ok { get { return Problems.Count == 0; } }

            public string ProblemText { get { return string.Join("；", Problems.ToArray()); } }
        }

        /// <summary>
        /// 启动前检查环境：Python + 后端依赖是硬要求，缺了就拉起 launcher\install_env.ps1 装一次；
        /// 装完复检，还不行就把安装日志显示出来并退出。整个过程只尝试一次，不反复重试。
        /// </summary>
        /// <param name="manual">true = 设置页手动点的「检查 / 修复环境」，允许再跑一次。</param>
        private bool PrepareEnv(bool manual)
        {
            return PrepareEnv(manual, null);
        }

        /// <summary>
        /// 同 <see cref="PrepareEnv(bool)"/>，但会把阶段回报出去（<paramref name="stage"/> 可为 null）。
        /// 装依赖可能跑好几分钟，遮罩要能显示「正在安装依赖」而不是让人以为卡死。
        /// </summary>
        private bool PrepareEnv(bool manual, Action<string> stage)
        {
            if (_envChecked && !manual) return true;
            _envChecked = true;

            if (stage != null) stage("检查运行环境…");
            var r = CheckEnv();
            if (r.Ok)
            {
                Ui(delegate { Log("环境", "环境检查通过：Python " + (r.Version ?? "-")); });
                // ⚠️ Warnings 在「检查通过」时也要打出来 —— 否则「依赖版本不符」这类
                //    只影响可选功能、但值得提醒的提示会被整段吞掉（没人看日志就白做了）。
                Ui(delegate { foreach (var w in r.Warnings) Log("环境", "提示：" + w); });
                // ⚠ **依赖齐备 ≠ 配置是本机的**：整目录拷到新电脑后，.env 的 DATA_DIR /
                //    DATA_SECRET_SEALED、embeddable Python 的 ._pth、dsh 插件路径里都可能
                //    还残留旧机器的绝对路径 → 后端照样起不来（实测：依赖自检全过 → 启动器
                //    判定「环境没问题」→ 从不执行安装脚本 → 换设备必然失败）。
                //    这里补跑一次 -ConfigOnly：不联网、不装依赖、只改有结论性判据的项、幂等。
                HealCrossDeviceConfig(stage);
                // AI 服务缺 node 时也自愈一次（装项目内便携版 Node + npm 依赖）。
                // 失败只警告、不阻断：AI 服务是可选功能，后端与网页不受影响。
                if (r.NodeMissing) HealAiRuntime(stage);
                return true;
            }
            Ui(delegate
            {
                foreach (var p in r.Problems) Log("环境", "缺失：" + p);
                foreach (var w in r.Warnings) Log("环境", "提示：" + w);
            });

            if (stage != null) stage("环境不完整，等待确认是否自动安装…");
            bool go = UiSync<bool>(delegate
            {
                return MessageBox.Show(this,
                    "环境检查未通过：\n  · " + r.ProblemText +
                    "\n\n是否现在自动安装？\n（创建 backend_fastapi\\.venv 并安装 requirements.txt，只尝试一次）",
                    AppTitle + " - 环境检查", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) == DialogResult.Yes;
            });
            if (!go) { EnvFail("环境不完整，且未执行安装（在提示框里选了「否」）", null); return false; }

            var ps1 = Path.Combine(_root, "launcher", "install_env.ps1");
            if (!File.Exists(ps1))
            {
                EnvFail("找不到安装脚本：" + ps1 + "\n项目目录可能没拷全（launcher / backend_fastapi / agent_dsh 都要有）。", null);
                return false;
            }
            // 脚本可能被拷贝 / 网盘 / 压缩搞坏（截断、改写、编码不对）：先校验完整性标记，
            // 并统一补上 UTF-8 BOM（Windows PowerShell 5.1 没 BOM 会按系统 ANSI 代码页读 .ps1）。
            string scriptProblem;
            var runnable = PrepareEnvScript(ps1, out scriptProblem);
            if (runnable == null) { EnvFail(scriptProblem, null); return false; }

            if (stage != null) stage("正在安装依赖（首次安装可能需要几分钟）…");
            Ui(delegate { Log("环境", "开始安装环境（launcher\\install_env.ps1）…"); });
            int code;
            var output = RunInstaller(runnable, out code, null, true, 20 * 60 * 1000);
            if (code != 0) { EnvFail("安装脚本退出码 " + code + "：" + ExitReason(code), output); return false; }

            var r2 = CheckEnv();
            if (!r2.Ok) { EnvFail("安装完成，但复检仍未通过：" + r2.ProblemText, output); return false; }

            Ui(delegate
            {
                Log("环境", "环境安装完成，复检通过：Python " + (r2.Version ?? "-"));
                if (!string.IsNullOrEmpty(r2.Python) && _tbPython != null)
                {
                    _tbPython.Text = r2.Python;
                    // 服务还没拉起时才改指向，避免丢掉已启动进程的句柄
                    if (_backend != null && _backend.Proc == null) _backend.Exe = r2.Python;
                    SaveSettingsQuiet();
                }
            });
            return true;
        }

        /// <summary>
        /// 跨设备配置自愈：依赖齐备时也补跑一次 <c>install_env.ps1 -ConfigOnly</c>。
        ///
        /// 为什么必须有这一步：**依赖装齐了 ≠ 配置是本机的**。整目录拷到新电脑后，
        /// .env 的 DATA_DIR / DATA_SECRET_SEALED、embeddable Python 的 ._pth、
        /// agent_dsh 的插件路径都可能还指着旧机器 → 后端照样起不来。
        /// 实测过的坑：依赖自检全过 → 启动器判定「环境没问题」→ 从不执行安装脚本
        /// → 换设备后必然失败，而且没有任何一处会提示原因。
        ///
        /// 纪律：
        ///   · 判据与动作全在脚本里（幂等、只改有结论性判据的项）→ 这里**不复制第二份判据逻辑**；
        ///   · -ConfigOnly 不联网、不装依赖、不校验依赖 → 不会拖慢启动、不会碰用户环境；
        ///   · 失败只写日志、**不阻断启动**（配置问题不该让程序直接起不来）；
        ///   · 每次进程启动只跑一次（PrepareEnv 里 _envChecked 缓存），不会反复刷。
        /// </summary>
        private void HealCrossDeviceConfig(Action<string> stage)
        {
            try
            {
                var ps1 = Path.Combine(_root, "launcher", "install_env.ps1");
                if (!File.Exists(ps1)) return;      // 老目录没这个脚本 → 跳过（不阻塞启动）

                string problem;
                var runnable = PrepareEnvScript(ps1, out problem);
                if (runnable == null)
                {
                    Ui(delegate { Log("环境", "配置自愈跳过：" + problem); });
                    return;
                }

                if (stage != null) stage("自愈跨设备配置…");
                int code;
                var output = RunInstaller(runnable, out code, "-ConfigOnly", false, 60 * 1000);
                if (code == 0)
                {
                    Ui(delegate { Log("环境", "跨设备配置自愈已执行（-ConfigOnly，未联网、未装依赖）。"); });
                }
                else
                {
                    Ui(delegate
                    {
                        Log("环境", "跨设备配置自愈退出码 " + code + "：" + ExitReason(code));
                        if (!string.IsNullOrEmpty(output)) Log("环境", output);
                    });
                }
            }
            catch (Exception ex)
            {
                Ui(delegate { Log("环境", "跨设备配置自愈出错：" + ex.Message); });
            }
        }

        /// <summary>
        /// AI 服务运行时自愈：本机没有 node 时补跑一次 <c>install_env.ps1 -RuntimeOnly</c>
        /// （下载项目内便携版 Node + 装 npm 依赖）。
        ///
        /// 为什么要有：换设备后 node 大概率没有，而 Node.js 官方有免安装的 Windows zip 版
        /// → 可以像 embeddable Python 那样自动装（免管理员权限、不写系统 PATH、不动注册表）。
        ///
        /// 纪律：
        ///   · 失败只警告、**不阻断启动** —— AI 服务（:3080）是可选功能，后端与网页不受影响；
        ///   · 只在「确实没找到 node」时跑（每进程一次），平时不联网、不下载；
        ///   · 装完把 node 路径回填到设置，否则下一轮仍按旧路径判定为缺失。
        /// </summary>
        private void HealAiRuntime(Action<string> stage)
        {
            try
            {
                var ps1 = Path.Combine(_root, "launcher", "install_env.ps1");
                if (!File.Exists(ps1)) return;      // 老目录没这个脚本 → 跳过

                string problem;
                var runnable = PrepareEnvScript(ps1, out problem);
                if (runnable == null)
                {
                    Ui(delegate { Log("环境", "AI 运行时自愈跳过：" + problem); });
                    return;
                }

                if (stage != null) stage("准备 AI 服务运行时（可能要下载 Node.js）…");
                int code;
                var output = RunInstaller(runnable, out code, "-RuntimeOnly", true, 20 * 60 * 1000);
                if (code == 0)
                {
                    Ui(delegate { Log("环境", "AI 服务运行时已准备（-RuntimeOnly）。"); });
                    var node = FindNode(_root);
                    if (!string.IsNullOrEmpty(node) && _tbNode != null)
                    {
                        _tbNode.Text = node;
                        SaveSettingsQuiet();
                    }
                }
                else
                {
                    Ui(delegate
                    {
                        Log("环境", "AI 服务运行时准备退出码 " + code + "：" + ExitReason(code));
                        if (!string.IsNullOrEmpty(output)) Log("环境", output);
                    });
                }
            }
            catch (Exception ex)
            {
                Ui(delegate { Log("环境", "AI 服务运行时准备出错：" + ex.Message); });
            }
        }

        /// <summary>检查 Python / 后端依赖（硬要求），以及 Node、node_modules（只提示）。</summary>
        private EnvCheck CheckEnv()
        {
            var r = new EnvCheck();

            string py = UiSync<string>(delegate
            {
                return ResolvePython();
            });
            r.Python = py;

            if (string.IsNullOrEmpty(py) || !File.Exists(py))
            {
                r.Problems.Add("未找到 Python 解释器（后端依赖它启动）");
            }
            else
            {
                int code;
                var ver = RunCapture(py, "-c \"import sys; print('%d.%d.%d' % sys.version_info[:3])\"", 30000, out code);
                if (code != 0 || string.IsNullOrWhiteSpace(ver))
                {
                    r.Problems.Add("Python 无法执行：" + py);
                }
                else
                {
                    r.Version = ver.Trim();
                    if (!VersionAtLeast(r.Version, 3, 9))
                        r.Problems.Add("Python 版本过低（" + r.Version + "，需要 3.9 及以上）");
                }

                int depCode;
                var depOut = RunCapture(py, "-c \"import uvicorn, fastapi, akshare, pypdf, multipart\"", 180000, out depCode);
                if (depCode != 0)
                {
                    // 依赖已装齐、只是 .pyd 被系统策略拦住时，报「依赖不完整」会把用户
                    // 引向反复重装（越装越乱）。这类错误必须单独给可执行的处理办法。
                    if (LooksLikeDllBlocked(depOut))
                        r.Problems.Add("依赖已装好，但 Windows 拦住了 pandas 的 DLL 加载（应用程序控制策略）"
                                     + "，需在本机关闭「智能应用控制」或把项目目录加入杀软信任区");
                    else
                        r.Problems.Add("后端依赖不完整（requirements.txt 没装齐）" + Brief(depOut));
                }

                // ---- 按 requirements.txt **逐包**核对「装没装」 ----
                // ⚠️ 单一来源：backend_fastapi\check_deps.py。
                //    不要再手抄 import 清单 —— 过去 launcher 与 install_env.ps1 各抄了一份，
                //    两份**都漏了 pypinyin**（11-05 才加进 requirements.txt，venv 却是 9-15 建的），
                //    于是缺它时这里判定「环境完整」→ 永远不触发安装 → 拼音搜索静默失效，
                //    而界面 / 后端 / 健康检查**全都正常**，没有任何一处会报错。
                //    脚本不存在 = 目录是老版本 → 跳过这项检查，不阻塞启动（老目录本来也没这要求）。
                var depsScript = Path.Combine(_root, "backend_fastapi", "check_deps.py");
                if (File.Exists(depsScript))
                {
                    int chkCode;
                    var chkOut = RunCapture(py, "\"" + depsScript + "\" --json", 60000, out chkCode);
                    var missing = ParseMissingDeps(chkOut);
                    if (missing.Count > 0)
                        r.Problems.Add("缺少依赖：" + string.Join("、", missing.ToArray())
                                     + "（按 requirements.txt 逐包核对）");
                    // ⚠️ **可选依赖缺失只提示、不拦启动**：缺 pypinyin 只会让
                    //    「股票名称拼音搜索」失效，其余功能照常 —— 离线设备上更不能
                    //    因为一个可选库把整个程序卡死。给出可执行的下一步即可。
                    foreach (var om in ParseOptionalMissing(chkOut))
                        r.Warnings.Add(om + "（可选依赖，缺失只让对应功能降级，不影响其它功能）；"
                                     + "修复：运行 launcher\\install_env.ps1 或在「服务控制台」点『检查/修复环境』");
                    // 版本不符只作**提示**，不进 Problems —— 越界的版本多半还能跑，
                    // 贸然降级可能打断正在运行的任务（pip 换版本会换掉已加载的 .pyd）。
                    foreach (var mm in ParseVersionMismatch(chkOut))
                        r.Warnings.Add(mm);
                }
            }

            string node = UiSync<string>(delegate
            {
                // 设置里存的 node 路径可能来自另一台电脑（文件不存在）→ 回退到自动探测
                return !string.IsNullOrEmpty(_tbNode.Text) && File.Exists(_tbNode.Text)
                    ? _tbNode.Text : FindNode(_root);
            });
            if (string.IsNullOrEmpty(node) || !File.Exists(node))
            {
                r.NodeMissing = true;
                r.Warnings.Add("未找到 Node.js：AI 服务（:3080）起不来，后端和网页不受影响");
            }
            else if (!Directory.Exists(Path.Combine(_root, "agent_dsh", "node_modules")))
                r.Warnings.Add("agent_dsh\\node_modules 缺失：AI 服务（:3080）起不来，后端和网页不受影响");

            return r;
        }

        /// <summary>解析 backend_fastapi\check_deps.py --json 的输出，取「可选依赖缺失」的包名。</summary>
        /// <remarks>
        /// 可选依赖（requirements.txt 里标了 `# optional`）缺失 = 只让对应功能降级，
        /// 不该拦住启动。解析不了就返回空列表（宁可漏报也别误报）。
        /// </remarks>
        private static List<string> ParseOptionalMissing(string jsonOut)
        {
            var list = new List<string>();
            try
            {
                var root = DepsJson(jsonOut);
                if (root == null) return list;
                var arr = J.Get(root, "optional_missing") as System.Collections.IList;
                if (arr == null) return list;
                foreach (var o in arr)
                {
                    string s = Convert.ToString(o);
                    if (!string.IsNullOrEmpty(s)) list.Add(s);
                }
            }
            catch { }
            return list;
        }

        /// <summary>解析 backend_fastapi\check_deps.py --json 的输出，取「版本不符」的说明。</summary>
        /// <remarks>
        /// 解析不了就返回空列表 —— **检查失败 ≠ 版本有问题**（宁可漏报也别误报）。
        /// </remarks>
        private static List<string> ParseVersionMismatch(string jsonOut)
        {
            var list = new List<string>();
            try
            {
                var root = DepsJson(jsonOut);
                if (root == null) return list;
                var arr = J.Get(root, "mismatch") as System.Collections.IList;
                if (arr == null) return list;
                foreach (var o in arr)
                {
                    var it = o as Dictionary<string, object>;
                    if (it == null) continue;
                    string name = J.StrAt(it, "name");
                    if (name.Length == 0) continue;
                    list.Add("依赖版本不符：" + name + " 装了 " + J.StrAt(it, "installed")
                             + "（要求 " + J.StrAt(it, "spec") + "）");
                }
            }
            catch { }
            return list;
        }

        /// <summary>解析 backend_fastapi\check_deps.py --json 的输出，取「没装的包名」列表。</summary>
        /// <remarks>
        /// 解析不了就返回空列表 —— **检查失败 ≠ 依赖缺失**。
        /// 宁可漏报（顶多不触发自动安装）也不要误报（把好好的环境说成缺一堆包，
        /// 引导用户去反复重装，越装越乱）。
        /// </remarks>
        private static List<string> ParseMissingDeps(string jsonOut)
        {
            var list = new List<string>();
            try
            {
                var root = DepsJson(jsonOut);
                if (root == null) return list;
                var arr = J.Get(root, "missing") as System.Collections.IList;
                if (arr == null) return list;
                foreach (var o in arr)
                {
                    string s = Convert.ToString(o);
                    if (!string.IsNullOrEmpty(s)) list.Add(s);
                }
            }
            catch { }
            return list;
        }

        /// <summary>从 check_deps.py 的输出里取出 JSON 段并反序列化。</summary>
        /// <remarks>
        /// ⚠️ RunCapture 把 stdout 与 stderr **合并**成一段文本，
        /// python 的警告等可能混在 JSON 前后 → 先截出 {...} 那一段再解析。
        /// </remarks>
        private static Dictionary<string, object> DepsJson(string jsonOut)
        {
            if (string.IsNullOrEmpty(jsonOut)) return null;
            int i = jsonOut.IndexOf('{');
            int j = jsonOut.LastIndexOf('}');
            if (i >= 0 && j > i) jsonOut = jsonOut.Substring(i, j - i + 1);
            return J.Ser().Deserialize<Dictionary<string, object>>(jsonOut);
        }

        /// <summary>跑一次环境安装脚本（PowerShell），输出实时进日志框，同时收集全文（失败时落盘 + 弹窗展示）。</summary>
        /// <remarks>
        /// 用 PowerShell 而不是 .bat：cmd 解析 .bat 有三个跨设备必踩的坑 ——
        /// 行尾被拷贝成 LF 会让 if/else 块整体错位、cmd 按控制台代码页读 UTF-8 中文会打乱字节对齐、
        /// 块里任何特殊字符都可能让整块语法崩掉。PowerShell 三样都不吃。
        /// </remarks>
        /// <param name="extraArgs">追加给脚本的参数（如 -ConfigOnly）；为空则不追加。</param>
        /// <param name="logEachLine">是否把脚本输出逐行写进日志（配置自愈走 false，避免每次启动刷屏）。</param>
        /// <param name="timeoutMs">超时上限（完整安装要几分钟；配置自愈给 60 秒就够）。</param>
        private string RunInstaller(string ps1, out int exitCode, string extraArgs, bool logEachLine, int timeoutMs)
        {
            var sb = new StringBuilder();
            var psi = new ProcessStartInfo();
            psi.FileName = "powershell.exe";
            // -Root 去掉结尾反斜杠：powershell 的参数解析里 "C:\路径\" 结尾的 \ 会把引号吃掉
            psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File \"" + ps1 + "\" -Root \"" +
                            _root.TrimEnd('\\') + "\" -Silent"
                            + (string.IsNullOrEmpty(extraArgs) ? "" : " " + extraArgs);
            psi.WorkingDirectory = _root;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;
            // pip 读 -r 的 requirements.txt 用的是 locale 编码：中文 Windows（GBK）上
            // 会直接 UnicodeDecodeError 崩掉，必须让子进程走 UTF-8。
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";

            // 超时上限由调用方给：完整安装 20 分钟（首次装 akshare / 拉 npm），配置自愈 60 秒
            exitCode = RunAndCollect(psi, timeoutMs, sb,
                logEachLine ? (Action<string>)(delegate(string line) { Ui(delegate { Log("环境", line); }); }) : null);
            return sb.ToString();
        }

        /// <summary>环境安装脚本的完整性标记（与 launcher\install_env.ps1 的 INTEGRITY 行一致）。</summary>
        private const string EnvScriptMarker = "STOCKPOOL_ENV_INSTALL_V2";

        /// <summary>
        /// 准备环境安装脚本：校验完整性标记 + 统一补 UTF-8 BOM，写到临时副本返回路径；
        /// 校验失败返回 null（problem 里说明原因）。
        /// </summary>
        /// <remarks>
        /// 校验完整性：脚本被拷贝 / 网盘 / 压缩搞坏（截断、改写、编码转换）时，
        /// 直接跑只会得到一堆看不懂的报错；先看标记能立刻指出「文件坏了，重新拷一份」。
        /// 补 BOM：Windows PowerShell 5.1 没有 BOM 就按系统 ANSI 代码页读 .ps1，
        /// 中文全乱码，甚至因乱码把语法拆坏。
        /// </remarks>
        private static string PrepareEnvScript(string ps1Path, out string problem)
        {
            problem = null;
            try
            {
                var bytes = File.ReadAllBytes(ps1Path);
                var text = new UTF8Encoding(false).GetString(bytes);
                if (text.Length > 0 && text[0] == '\uFEFF') text = text.Substring(1);
                if (text.IndexOf(EnvScriptMarker, StringComparison.Ordinal) < 0)
                {
                    problem = "安装脚本 " + ps1Path + " 已损坏或被改写（缺少完整性标记 " + EnvScriptMarker + "）。\n"
                              + "请把整个项目目录重新拷贝一份（launcher / backend_fastapi / agent_dsh 都要有）。";
                    return null;
                }
                var tmp = Path.Combine(Path.GetTempPath(), "StockPool_install_env.ps1");
                File.WriteAllText(tmp, text, new UTF8Encoding(true));   // 带 BOM
                return tmp;
            }
            catch (Exception ex)
            {
                problem = "安装脚本读取失败：" + ex.Message;
                return null;
            }
        }

        /// <summary>跑一条命令并拿到输出（用于探测 Python 版本、依赖是否齐全）。</summary>
        private static string RunCapture(string exe, string args, int timeoutMs, out int exitCode)
        {
            var sb = new StringBuilder();
            var psi = new ProcessStartInfo();
            psi.FileName = exe;
            psi.Arguments = args;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            exitCode = RunAndCollect(psi, timeoutMs, sb, null);
            return sb.ToString();
        }

        /// <summary>启动进程：异步收集 stdout/stderr，超时直接终止，返回退出码（-1 = 超时或异常）。</summary>
        private static int RunAndCollect(ProcessStartInfo psi, int timeoutMs, StringBuilder sink, Action<string> onLine)
        {
            try
            {
                using (var p = new Process())
                {
                    p.StartInfo = psi;
                    p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                    {
                        if (e.Data == null) return;
                        if (sink != null) lock (sink) sink.AppendLine(e.Data);
                        if (onLine != null) onLine(e.Data);
                    };
                    p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                    {
                        if (e.Data == null) return;
                        var tagged = Program.TagStderrLine(e.Data);
                        if (sink != null) lock (sink) sink.AppendLine(tagged);
                        if (onLine != null) onLine(tagged);
                    };
                    p.Start();
                    p.BeginOutputReadLine();
                    p.BeginErrorReadLine();

                    if (!p.WaitForExit(timeoutMs))
                    {
                        try { p.Kill(); } catch { }
                        p.WaitForExit(5000);
                        if (sink != null) sink.AppendLine("[timeout] 超过 " + (timeoutMs / 1000) + " 秒仍未结束，已终止。");
                        return -1;
                    }
                    p.WaitForExit();   // 等异步读取把剩下的输出收完
                    return p.ExitCode;
                }
            }
            catch (Exception ex)
            {
                if (sink != null) sink.AppendLine("[error] " + ex.Message);
                return -1;
            }
        }

        /// <summary>环境装不上：日志框切到「环境」+ 弹窗显示原因和日志末尾，然后退出程序。</summary>
        private void EnvFail(string reason, string installLog)
        {
            string path = "";
            try
            {
                var dir = Path.GetDirectoryName(_settingsPath);
                if (!Directory.Exists(dir)) Directory.CreateDirectory(dir);
                path = Path.Combine(dir, "env-install.log");
                File.WriteAllText(path, installLog ?? "(没有安装输出)", Encoding.UTF8);
            }
            catch { path = ""; }

            Ui(delegate
            {
                Log("环境", "==== 环境检查 / 安装失败：" + reason + " ====");
                if (!string.IsNullOrEmpty(path)) Log("环境", "完整安装日志：" + path);
                if (_logSource != null)
                {
                    _logSource.SelectedItem = "环境";
                    RenderLog();
                }
                ShowSystemLog();   // 系统页 → 日志子页（页签下标随页面增删会变，别写死）

                var sb = new StringBuilder();
                sb.AppendLine("环境检查 / 安装未通过，程序将退出。");
                sb.AppendLine();
                sb.AppendLine("原因：" + reason);
                // 日志要「开头 + 关键错误行 + 末尾」三段：根因常在最前面
                // （脚本一启动就炸时，尾部只剩善后信息），只给尾部会把真正的第一条报错截掉。
                var head = Head(installLog, 6);
                var keys = KeyLines(installLog, 8);
                var tail = Tail(installLog, 20);
                if (!string.IsNullOrEmpty(head))
                {
                    sb.AppendLine();
                    sb.AppendLine("---- 安装日志开头 ----");
                    sb.AppendLine(head);
                }
                if (!string.IsNullOrEmpty(keys))
                {
                    sb.AppendLine();
                    sb.AppendLine("---- 关键错误行 ----");
                    sb.AppendLine(keys);
                }
                if (!string.IsNullOrEmpty(tail))
                {
                    sb.AppendLine();
                    sb.AppendLine("---- 安装日志末尾 ----");
                    sb.AppendLine(tail);
                }
                if (!string.IsNullOrEmpty(path))
                {
                    sb.AppendLine();
                    sb.AppendLine("完整日志：" + path);
                }
                if (LooksLikeDllBlocked(installLog))
                {
                    sb.AppendLine();
                    sb.AppendLine("---- 这多半是本机安全策略拦了 pandas 的 DLL，不是依赖没装好 ----");
                    sb.AppendLine("1) Win11 智能应用控制：设置 > 隐私和安全性 > Windows 安全中心 >");
                    sb.AppendLine("   应用和浏览器控制 > 智能应用控制 > 关闭（需重启；关闭后不可再开）");
                    sb.AppendLine("2) 杀毒 / 安全软件（360、火绒、电脑管家）：把项目目录加入信任区，或临时退出后重试");
                    sb.AppendLine("3) 虚拟环境是从别的电脑拷来的：删除 backend_fastapi\\venv 与 .venv 后重跑安装");
                }
                sb.AppendLine();
                sb.AppendLine("也可以手动运行下面这条命令排查（PowerShell）：");
                sb.AppendLine("  powershell -NoProfile -ExecutionPolicy Bypass -File \"" +
                              Path.Combine(_root, "launcher", "install_env.ps1") + "\" -Root \"" + _root.TrimEnd('\\') + "\"");
                MessageBox.Show(this, sb.ToString(), AppTitle + " - 环境错误",
                    MessageBoxButtons.OK, MessageBoxIcon.Error);
                Application.Exit();
            });
        }

        private static string ExitReason(int code)
        {
            switch (code)
            {
                case 1: return "项目根目录不对，找不到 backend_fastapi\\requirements.txt";
                case 2: return "本机没有可用的 Python 3，请先安装 3.9 及以上版本并勾选 Add to PATH";
                case 3: return "创建虚拟环境 backend_fastapi\\.venv 失败，或里面没有 pip";
                case 4: return "pip 安装依赖失败（默认源与清华镜像都失败，多为断网 / 代理 / 杀软拦截）";
                case 5: return "依赖装完仍无法导入（若日志出现「应用程序控制策略已阻止此文件」，是本机安全策略拦了 pandas 的 DLL）";
                case -1: return "安装超时或无法启动安装进程";
                default: return "未知错误";
            }
        }

        /// <summary>
        /// 判断导入失败是不是「本机安全策略拦住了未签名的 .pyd」。
        /// 典型文本：DLL load failed while importing _libs: 应用程序控制策略已阻止此文件 /
        /// Application Control policy has blocked this file。这类问题重装依赖无效。
        /// </summary>
        private static bool LooksLikeDllBlocked(string text)
        {
            if (string.IsNullOrEmpty(text)) return false;
            if (text.IndexOf("应用程序控制策略", StringComparison.Ordinal) >= 0) return true;
            if (text.IndexOf("DLL load failed", StringComparison.OrdinalIgnoreCase) >= 0) return true;
            if (text.IndexOf("Application Control", StringComparison.OrdinalIgnoreCase) >= 0) return true;
            return false;
        }

        private static bool VersionAtLeast(string v, int major, int minor)
        {
            try
            {
                var parts = v.Split('.');
                int ma = int.Parse(parts[0]);
                int mi = parts.Length > 1 ? int.Parse(parts[1]) : 0;
                return ma > major || (ma == major && mi >= minor);
            }
            catch { return true; }   // 解析不出版本就当够用，避免误报
        }

        /// <summary>取输出的头一行（去掉空行），用来在提示里说明缺了什么。</summary>
        private static string Brief(string text)
        {
            if (string.IsNullOrEmpty(text)) return "";
            foreach (var line in text.Replace("\r", "").Split('\n'))
            {
                var t = line.Trim();
                if (t.Length == 0) continue;
                if (t.Length > 160) t = t.Substring(0, 160) + "…";
                return "（" + t + "）";
            }
            return "";
        }

        private static string Tail(string text, int lines)
        {
            if (string.IsNullOrEmpty(text)) return "";
            var all = text.Replace("\r", "").Split('\n');
            int from = Math.Max(0, all.Length - lines);
            var sb = new StringBuilder();
            for (int i = from; i < all.Length; i++)
            {
                var t = all[i];
                if (t.Length > 200) t = t.Substring(0, 200) + "…";
                sb.AppendLine(t);
            }
            return sb.ToString();
        }

        /// <summary>取日志开头若干行（根因常在最前面：脚本一启动就炸时，尾部只剩善后信息）。</summary>
        private static string Head(string text, int lines)
        {
            if (string.IsNullOrEmpty(text)) return "";
            var all = text.Replace("\r", "").Split('\n');
            var sb = new StringBuilder();
            for (int i = 0; i < all.Length && i < lines; i++)
            {
                var t = all[i];
                if (t.Length > 200) t = t.Substring(0, 200) + "…";
                sb.AppendLine(t);
            }
            return sb.ToString();
        }

        /// <summary>从日志里挑出「关键错误行」——含报错关键字的那些行（跨设备排查最有用的一段）。</summary>
        private static string KeyLines(string text, int max)
        {
            if (string.IsNullOrEmpty(text)) return "";
            string[] keys = {
                "FATAL", "ERROR", "err]", "Traceback", "Exception",
                "不是内部或外部命令", "unexpected at this time",
                "失败", "错误", "找不到", "损坏"
            };
            var all = text.Replace("\r", "").Split('\n');
            var sb = new StringBuilder();
            int n = 0;
            for (int i = 0; i < all.Length && n < max; i++)
            {
                var t = all[i];
                if (t.Length == 0) continue;
                bool hit = false;
                foreach (var k in keys)
                {
                    if (t.IndexOf(k, StringComparison.OrdinalIgnoreCase) >= 0) { hit = true; break; }
                }
                if (!hit) continue;
                if (t.Length > 200) t = t.Substring(0, 200) + "…";
                sb.AppendLine(t);
                n++;
            }
            return sb.ToString();
        }

        #endregion

        #region 服务管控

        private void InitServices()
        {
            var py = ResolvePython();
            var node = string.IsNullOrEmpty(_tbNode.Text) ? FindNode(_root) : _tbNode.Text;

            _backend = new ServiceItem();
            _backend.Name = "后端";
            _backend.Exe = py;
            // --log-config：把 uvicorn 的启动横幅从 stderr 改到 stdout。
            // 启动器按输出流打标签（stderr → [err]），而这些横幅是 INFO，
            // 不打这行就会每次启动都显示成 [err] INFO: ... 看着像报错。
            // 真正的告警 / 异常仍写 stderr，仍会带 [err]（那是对的）。
            _backend.Args = "-m uvicorn main:app --host 127.0.0.1 --port 8000"
                          + " --log-config \""
                          + Path.Combine(_root, "backend_fastapi", "uvicorn_logging.json") + "\"";
            _backend.WorkDir = Path.Combine(_root, "backend_fastapi");
            _backend.HealthUrl = "http://127.0.0.1:8000/health";

            var dshBin = Path.Combine(_root, "agent_dsh", "node_modules", "@deepseek-ai", "dsh", "lib", "bin.js");
            _dsh = new ServiceItem();
            _dsh.Name = "AI服务";
            _dsh.Exe = node;
            _nodeExe = node;   // 记下来：生成 cordis.runtime.yml 时还要用
            _dsh.Args = "\"" + dshBin + "\" web --patch cordis.runtime.yml";
            _dsh.WorkDir = Path.Combine(_root, "agent_dsh");
            _dsh.HealthUrl = "http://127.0.0.1:3080/";
        }

        /// <summary>
        /// 启动主流程（**在后台线程上跑**）：环境检查 → 拉起后端（必须）→ 拉起 AI 服务（可选）。
        ///
        /// 界面反馈一律经 <see cref="BootStage"/> 报给启动遮罩：主窗体已经显示，
        /// 这段时间只有顶部状态灯在变，用户看着像「双击没反应」（待办：后端拉起前显示加载界面）。
        /// </summary>
        private void Boot()
        {
            RefreshStatus(true);
            _bootRunning = true;
            if (_bootOverlay != null) _bootOverlay.BeginLoading();

            var th = new Thread(delegate() { BootCore(); });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>启动主流程本体（后台线程）。阶段通过 <see cref="BootStage"/> 报给遮罩。</summary>
        private void BootCore()
        {
            try
            {
                bool autoStart = UiSync<bool>(delegate { return _ckAutoStart != null && _ckAutoStart.Checked; });

                // ⭐ 先探一次后端：**已经在跑就不要用遮罩挡住界面** —— 用户能立刻开始用，
                // 遮罩只在「真要等后端」时才出现（验收：后端已运行 → 遮罩不明显闪烁）。
                bool backendAlive = Probe(_backend.HealthUrl, 800);
                if (autoStart && !backendAlive) BootShowOverlay("检查运行环境…", 0);

                // 先把环境跑通：缺依赖就装一次，装不上直接退出（不做第二次尝试）
                if (!PrepareEnv(false, BootStage)) { BootFailed("环境检查未通过，详见运行日志", false); return; }

                if (!autoStart)
                {
                    Ui(delegate { RefreshStatus(false); });
                    BootFinish();
                    return;
                }

                if (!Probe(_backend.HealthUrl, 1500))
                {
                    Ui(delegate { Log("系统", "正在启动后端…"); });
                    Ui(delegate { StartBackend(false); });
                    BootStage("等待后端服务就绪…", 45);
                    WaitListenBanner(_backend, 45);
                    if (!WaitHealth(_backend, 45))
                    {
                        BootFailed("后端服务在 45 秒内没有就绪（健康检查未通过）", true);
                        return;
                    }
                }
                else
                {
                    Ui(delegate { Log("系统", "检测到后端已在运行（由其他进程启动，本程序不抢占）"); });
                }

                // 后端就绪 → 放行。AI 服务不是必需项（缺了只影响 AI 问答），
                // 继续在后台起，不占着遮罩不让用户进主界面。
                BootFinish();

                if (!Probe(_dsh.HealthUrl, 1500))
                {
                    Ui(delegate { Log("系统", "正在启动 AI 服务…"); });
                    Ui(delegate { StartDsh(false); });
                    WaitHealth(_dsh, 30);
                }
                else
                {
                    // AI 服务已经在跑（多半是之前手动起的）。仍把 cordis.runtime.yml 按当前目录刷一遍：
                    // 那个进程加载的可能是**旧机器**的插件路径，下次重启才会暴露出来。
                    Ui(delegate { EnsureDshRuntimePatch(); });
                    Ui(delegate { Log("系统", "检测到 AI 服务已在运行"); });
                }
                Ui(delegate { RefreshStatus(false); });
            }
            catch (Exception ex)
            {
                Ui(delegate { Log("系统", "启动流程异常：" + ex.Message); });
                BootFailed("启动流程异常：" + ex.Message, true);
            }
        }

        /// <summary>显示遮罩并设定初始阶段（UI 线程执行）。</summary>
        private void BootShowOverlay(string stage, int limit)
        {
            Ui(delegate
            {
                if (_bootOverlay == null) return;
                _bootOverlay.SetStage(stage, limit);
                _bootOverlay.ShowOverlay();
            });
        }

        /// <summary>报当前阶段给启动遮罩（后台线程调用，内部切回 UI 线程）。</summary>
        private void BootStage(string text)
        {
            BootStage(text, 0);
        }

        /// <summary>报当前阶段 + 该阶段上限秒数（0 = 未知，遮罩据此显示倒计时）。</summary>
        private void BootStage(string text, int limit)
        {
            Ui(delegate { if (_bootOverlay != null) _bootOverlay.SetStage(text, limit); });
        }

        /// <summary>启动完成：收掉遮罩，界面放行。</summary>
        private void BootFinish()
        {
            _bootRunning = false;
            Ui(delegate
            {
                if (_bootOverlay != null) _bootOverlay.HideOverlay();
            });
        }

        /// <summary>启动失败：遮罩切错误态（可重试）或直接收起（环境失败会弹窗并退出程序）。</summary>
        private void BootFailed(string reason, bool retryable)
        {
            _bootRunning = false;
            Ui(delegate
            {
                Log("系统", "启动未完成：" + reason);
                if (_bootOverlay == null) return;
                if (!retryable) { _bootOverlay.HideOverlay(); return; }
                _bootOverlay.ShowError(reason);
                _bootOverlay.ShowOverlay();
            });
        }

        /// <summary>遮罩上的「重试」：重跑一遍启动流程（环境已检过，不会重复安装）。</summary>
        private void BootRetry()
        {
            if (_bootRunning) return;   // 已经在跑，别再起一条启动线程
            Log("系统", "手动重试启动…");
            _bootRunning = true;
            if (_bootOverlay != null)
            {
                _bootOverlay.BeginLoading();
                _bootOverlay.SetStage("检查运行环境…", 0);
                _bootOverlay.ShowOverlay();
            }
            var th = new Thread(delegate() { BootCore(); });
            th.IsBackground = true;
            th.Start();
        }

        /// <summary>遮罩上的「查看日志」：收起遮罩并跳到系统页的日志子页。</summary>
        private void BootViewLog()
        {
            if (_bootOverlay != null) _bootOverlay.HideOverlay();
            ShowSystemLog();
        }

        /// <summary>先等后端 stdout 的 Uvicorn 监听横幅，再给事件循环 0.7 秒稳定窗口。</summary>
        private static void WaitListenBanner(ServiceItem svc, int seconds)
        {
            // 外部已运行但首轮 Probe 超时时不该干等 stdout（拿不到别人子进程的输出）。
            if (!svc.Owned && Probe(svc.HealthUrl, 500)) { Thread.Sleep(700); return; }
            for (int i = 0; i < seconds * 4; i++)
            {
                if (svc.ListenBannerSeen) break;
                if (!svc.Owned && Probe(svc.HealthUrl, 500)) break;
                Thread.Sleep(250);
            }
            if (svc.ListenBannerSeen || Probe(svc.HealthUrl, 500)) Thread.Sleep(700);
        }

        /// <summary>轮询健康检查直到就绪或超时；返回是否就绪。</summary>
        private static bool WaitHealth(ServiceItem svc, int seconds)
        {
            for (int i = 0; i < seconds * 2; i++)
            {
                if (Probe(svc.HealthUrl, 1500)) return true;
                Thread.Sleep(500);
            }
            return false;
        }

        private static int PortOf(ServiceItem svc)
        {
            var m = System.Text.RegularExpressions.Regex.Match(svc.HealthUrl ?? "", @":(\d+)");
            return m.Success ? int.Parse(m.Groups[1].Value) : 0;
        }

        /// <summary>返回占用指定 TCP 端口的 LISTENING 进程 PID；无则返回 0。</summary>
        private static int PidOnPort(int port)
        {
            try
            {
                var psi = new ProcessStartInfo("cmd.exe", "/c netstat -ano | findstr :" + port)
                {
                    RedirectStandardOutput = true,
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                using (var p = Process.Start(psi))
                {
                    var outp = p.StandardOutput.ReadToEnd();
                    p.WaitForExit();
                    foreach (var line in outp.Split('\n'))
                    {
                        var s = line.Trim();
                        if (!s.Contains("LISTENING")) continue;
                        var parts = System.Text.RegularExpressions.Regex.Split(s, @"\s+");
                        for (int i = parts.Length - 1; i >= 0; i--)
                        {
                            int pid;
                            if (int.TryParse(parts[i], out pid) && pid > 0) return pid;
                        }
                    }
                }
            }
            catch { }
            return 0;
        }

        /// <summary>启动服务前，若目标端口被「不响应健康检查」的残留进程占着，清理之，
        /// 避免 uvicorn / node 因 Address already in use 起不来。
        /// 等价旧「启动系统.bat」里 kill 占用 8000 旧进程那段；若端口被健康进程占用
        /// （Probe 成功）则不抢，由调用方复用。</summary>
        private static void ClearDeadPort(ServiceItem svc)
        {
            if (Probe(svc.HealthUrl, 1200)) return;          // 健康进程在跑 → 不抢
            int pid = PidOnPort(PortOf(svc));
            if (pid <= 0) return;
            try
            {
                var proc = Process.GetProcessById(pid);
                proc.Kill();
                proc.WaitForExit(3000);
            }
            catch { /* 已退出或无权限 */ }
            for (int i = 0; i < 40; i++)                     // 等端口真正释放
            {
                if (PidOnPort(PortOf(svc)) <= 0) break;
                Thread.Sleep(250);
            }
        }

        private void StartBackend(bool warn)
        {
            StartOne(_backend, warn);
        }

        private void StartDsh(bool warn)
        {
            // 先把 cordis.runtime.yml 生成出来 —— dsh 启动参数里写死的就是它。
            // 模板 cordis.patch.yml 里的 __PLUGIN_BASE__ 是占位符，不替换的话
            // dsh 加载不到插件目录（而 dsh 仍然「启动成功」，只是插件静默不生效）。
            EnsureDshRuntimePatch();
            StartOne(_dsh, warn);
        }

        /// <summary>
        /// 生成 agent_dsh\cordis.runtime.yml：把模板 cordis.patch.yml 里的 __PLUGIN_BASE__
        /// 替换成**当前机器上**的插件目录绝对路径（项目换目录 / 拷到别的电脑后依然可用）。
        /// 启动器一直用「--patch cordis.runtime.yml」，而这个文件此前没有任何生成入口 ——
        /// 换机器后 plugins 路径失配，AI 服务的插件会静默不生效。
        /// 失败不阻断启动：只是 AI 侧能力退化，股票池与估值不受影响。
        /// </summary>
        private void EnsureDshRuntimePatch()
        {
            try
            {
                var dir = Path.Combine(_root, "agent_dsh");
                var script = Path.Combine(dir, "generate-patch.mjs");
                var target = Path.Combine(dir, "cordis.runtime.yml");
                if (!File.Exists(script)) return;

                // 已经是当前机器的插件路径就别重跑（起一次 node 要 ~100ms，而这条路径会被调多次）
                var pluginBase = "file:///" + Path.Combine(dir, "plugins").Replace('\\', '/');
                if (File.Exists(target))
                {
                    try
                    {
                        if (File.ReadAllText(target, Encoding.UTF8).Contains(pluginBase)) return;
                    }
                    catch { /* 读不了就当它是坏的，重新生成 */ }
                }

                if (string.IsNullOrEmpty(_nodeExe) || !File.Exists(_nodeExe))
                {
                    Log("系统", "未找到 node，跳过生成 cordis.runtime.yml（AI 服务不可用）");
                    return;
                }

                var psi = new ProcessStartInfo(_nodeExe, "\"" + script + "\"");
                psi.WorkingDirectory = dir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = true;
                psi.RedirectStandardError = true;
                psi.StandardOutputEncoding = Encoding.UTF8;
                psi.StandardErrorEncoding = Encoding.UTF8;

                var sb = new StringBuilder();
                int code = RunAndCollect(psi, 20000, sb, null);
                if (code == 0)
                {
                    Log("系统", "已生成 cordis.runtime.yml（插件路径按当前目录重算）");
                }
                else
                {
                    Log("系统", "生成 cordis.runtime.yml 失败（退出码 " + code + "）：" + sb.ToString().Trim());
                }
            }
            catch (Exception ex)
            {
                Log("系统", "生成 cordis.runtime.yml 失败：" + ex.Message);
            }
        }

        private void StartOne(ServiceItem svc, bool warn, bool force = false)
        {
            try
            {
                if (!force && (svc.Alive || Probe(svc.HealthUrl, 1200)))
                {
                    if (warn) Msg(svc.Name + " 已在运行");
                    return;
                }
                if (string.IsNullOrEmpty(svc.Exe) || !File.Exists(svc.Exe))
                {
                    Msg("未找到可执行文件：" + svc.Exe + "\n请在「设置」页指定正确路径。");
                    return;
                }
                ClearDeadPort(svc);
                svc.Start(delegate(string line) { Log(svc.Name, line); });
                Log("系统", svc.Name + " 已发起启动（" + Path.GetFileName(svc.Exe) + "）");
                RefreshStatus(false);
            }
            catch (Exception ex)
            {
                Msg("启动 " + svc.Name + " 失败：" + ex.Message);
            }
        }

        private void StopBackend(bool warn)
        {
            StopOne(_backend, warn);
        }

        private void StopDsh(bool warn)
        {
            StopOne(_dsh, warn);
        }

        private void StopOne(ServiceItem svc, bool warn)
        {
            if (!svc.Alive)
            {
                // 后端可能由外部进程启动（本程序没持有句柄，Owned=false，Proc==null）：
                // 这种进程 svc.Alive 为 false，原来直接 return 会导致「停止/重启」无效
                // （重启时旧进程没被停掉，新进程又撞实例锁失败）。故从 /health 取 pid 结束它。
                if (KillByHealth(svc))
                {
                    Log("系统", svc.Name + " 已停止（结束外部启动的进程）");
                    RefreshStatus(false);
                    return;
                }
                svc.Owned = false;
                if (warn) Msg(svc.Name + " 未在运行");
                RefreshStatus(false);
                return;
            }
            svc.Stop(delegate(string line) { Log(svc.Name, line); });
            Log("系统", svc.Name + " 已停止");
            RefreshStatus(false);
        }

        /// <summary>结束「非本程序启动」的后端：从 /health 取 pid 后 Kill。返回是否真的结束了进程。</summary>
        private static bool KillByHealth(ServiceItem svc)
        {
            string body;
            if (!Probe(svc.HealthUrl, 1200, out body)) return false;
            var pidStr = JsonValue(body, "pid");
            int pid;
            if (int.TryParse(pidStr, out pid) && pid > 0)
            {
                try
                {
                    Process.GetProcessById(pid).Kill();
                    return true;
                }
                catch { return false; }
            }
            return false;
        }

        private static void WaitStop(ServiceItem svc, int seconds)
        {
            // 轮询直到后端端口不再响应（旧进程真正退出、端口释放），避免新进程因端口占用/Probe 误判而启动失败
            for (int i = 0; i < seconds * 4; i++)
            {
                if (!Probe(svc.HealthUrl, 800)) return;
                Thread.Sleep(250);
            }
        }

        private void Restart(ServiceItem svc)
        {
            var th = new Thread(delegate()
            {
                UiSync<bool>(delegate { StopOne(svc, false); return true; });
                WaitStop(svc, 20);                            // 等旧进程真正退出、端口释放
                if (Probe(svc.HealthUrl, 1000))
                {
                    Ui(delegate { Msg("旧服务未停止，重启未完成。请检查服务控制台。"); });
                    return;
                }
                UiSync<bool>(delegate { if (svc == _dsh) EnsureDshRuntimePatch(); StartOne(svc, false, true); return true; });
                WaitHealth(svc, 45);
                Ui(delegate {
                    RefreshStatus(false);
                    if (!Probe(svc.HealthUrl, 1000)) Msg("服务重启失败，请检查运行日志。");
                    if (svc == _backend) { RefreshDataDir(); DlPickLatestTask(); }
                });
            });
            th.IsBackground = true;
            th.Start();
        }

        private void RefreshStatus(bool initial)
        {
            if (_statusRefreshing || _backend == null || _dsh == null) return;
            _statusRefreshing = true;
            var thread = new Thread(delegate()
            {
                string body;
                bool bOk = Probe(_backend.HealthUrl, 1500, out body);
                bool aOk = Probe(_dsh.HealthUrl, 1500);
                Ui(delegate {
                    try { RenderServiceStatus(initial, bOk, aOk, body); }
                    finally { _statusRefreshing = false; }
                });
            });
            thread.IsBackground = true;
            thread.Start();
        }

        private void RenderServiceStatus(bool initial, bool bOk, bool aOk, string body)
        {
            var ver = JsonValue(body, "api_version");
            var detail = JsonValue(body, "backend_detail");

            if (bOk)
            {
                if (!_backendWasOk)
                {
                    _backendWasOk = true;
                    // 版本 / commit / 启动时间 / Python / LLM 状态只在日志里留痕，状态栏不再显示。
                    Log("后端", "后端就绪：接口版本 v" + (ver ?? "-") + " · " + (detail ?? "-"));
                    // 后端就绪后补一次：设置页/下载页的首次刷新往往早于后端启动，
                    // 只刷一次的话通达信路径会一直显示成空（看起来像配置丢了）。
                    RefreshTdx();
                    RefreshDataDir();
                    DlPickLatestTask();
                    DlRefreshTdx();
                    // 后端就绪后恢复上次的个股 / 指标 / 筹码 / 周期（只做一次）
                    StockRestoreSession();
                    // 后端就绪后补一次：回测结果页「基准对比」的指数清单。
                    // 构造阶段那次请求必然落在「后端还没起来」的窗口里（启动器先起前端、
                    // 后拉后端），而清单取不到时是**不锁死**的 —— 这里补一次就回来了。
                    StReloadBenchList();
                }
                SetDot(_lbBackendDot, C.OkGreen, "后端 :8000 · 正常");
                if (_lbBackendState != null) _lbBackendState.Text = "状态：运行中" + (_backend.Owned ? "（本程序启动）" : "（其他进程启动）");
            }
            else if (_backend != null && (_backend.Alive || _backend.Starting))
            {
                SetDot(_lbBackendDot, Color.Orange, "后端 :8000 · 启动中");
                if (_lbBackendState != null) _lbBackendState.Text = "状态：启动中…";
            }
            else
            {
                _backendWasOk = false;           // 后端重启后会重新补一次配置刷新
                SetDot(_lbBackendDot, Color.Gray, "后端 :8000 · 未运行");
                if (_lbBackendState != null) _lbBackendState.Text = "状态：未运行";
            }

            if (aOk)
            {
                SetDot(_lbAiDot, C.OkGreen, "AI 服务 :3080 · 正常");
                if (_lbAiState != null) _lbAiState.Text = "状态：运行中";
            }
            else if (_dsh != null && (_dsh.Alive || _dsh.Starting))
            {
                SetDot(_lbAiDot, Color.Orange, "AI 服务 :3080 · 启动中");
                if (_lbAiState != null) _lbAiState.Text = "状态：启动中…";
            }
            else
            {
                SetDot(_lbAiDot, Color.Gray, "AI 服务 :3080 · 未运行");
                if (_lbAiState != null) _lbAiState.Text = "状态：未运行（未启动不影响股票池与估值功能）";
            }

            if (bOk && _backend != null) _backend.Starting = false;
            if (aOk && _dsh != null) _dsh.Starting = false;

            if (_lbEnvState != null)
            {
                var f = Path.Combine(_root, "backend_fastapi", ".env");
                _lbEnvState.Text = File.Exists(f) ? "状态：已配置 .env" : "状态：缺少 .env（LLM 相关功能不可用）";
                _lbEnvState.ForeColor = File.Exists(f) ? Color.ForestGreen : Color.IndianRed;
            }
            if (initial && _lbBackendAddr != null) _lbBackendAddr.Text = "地址：http://127.0.0.1:8000   （Python：" + Path.GetFileName(_backend.Exe ?? "-") + "）";
        }

        private static void SetDot(Label lb, Color color, string text)
        {
            if (lb == null) return;
            lb.ForeColor = color;
            lb.Text = "● " + text;
        }

        private static string JsonValue(string json, string key)
        {
            if (string.IsNullOrEmpty(json)) return null;
            try
            {
                var js = new JavaScriptSerializer();
                var d = js.DeserializeObject(json) as Dictionary<string, object>;
                if (d == null || !d.ContainsKey(key)) return null;
                var v = d[key];
                if (v == null) return null;
                return Convert.ToString(v);
            }
            catch { return null; }
        }

        #endregion

        #region 日志 / 打开动作

        private void Log(string tag, string text)
        {
            if (text == null) return;
            if (InvokeRequired) { Ui(delegate { Log(tag, text); }); return; }
            var line = DateTime.Now.ToString("HH:mm:ss") + "  " + text;
            _logs.Add(new LogEntry { Tag = tag, Text = line });
            if (_logs.Count > 4000) _logs.RemoveRange(0, _logs.Count - 4000);
            if (_logBox == null || _logSource == null) return;
            var sel = Convert.ToString(_logSource.SelectedItem);
            if (sel == "全部" || sel == tag) _logBox.AppendText(line + "\r\n");
        }

        private void RenderLog()
        {
            if (_logBox == null || _logSource == null) return;
            var sel = Convert.ToString(_logSource.SelectedItem);
            _logBox.Clear();
            var sb = new StringBuilder();
            foreach (var e in _logs)
            {
                if (sel == "全部" || sel == e.Tag) sb.AppendLine(e.Text);
            }
            _logBox.Text = sb.ToString();
            _logBox.SelectionStart = _logBox.TextLength;
            _logBox.ScrollToCaret();
        }

        private void ReadErrorLog()
        {
            var f = Path.Combine(_root, "backend_fastapi", "uvicorn-error.log");
            if (!File.Exists(f)) { Msg("暂无 uvicorn-error.log"); return; }
            try
            {
                var lines = File.ReadAllLines(f, Encoding.UTF8);
                int from = Math.Max(0, lines.Length - 300);
                var sb = new StringBuilder();
                for (int i = from; i < lines.Length; i++) sb.AppendLine(lines[i]);
                _logSource.SelectedItem = "系统";
                Log("系统", "---- uvicorn-error.log 末尾 ----");
                _logBox.AppendText(sb.ToString());
            }
            catch (Exception ex) { Msg("读取失败：" + ex.Message); }
        }

        private void OpenWeb()
        {
            var f = Path.Combine(_root, "frontend", "home", "index.html");
            if (!File.Exists(f)) { Msg("未找到 frontend\\home\\index.html"); return; }
            WebWindow.Show("股票池追踪系统", UrlWithTheme(new Uri(f).AbsoluteUri));
        }

        private static void OpenDir(string path)
        {
            try
            {
                if (File.Exists(path)) Process.Start("explorer.exe", "/select,\"" + path + "\"");
                else if (Directory.Exists(path)) Process.Start("explorer.exe", "\"" + path + "\"");
                else MessageBox.Show("路径不存在：" + path);
            }
            catch (Exception ex) { MessageBox.Show("打开失败：" + ex.Message); }
        }

        #endregion

        #region 托盘与退出

        private void InitTray()
        {
            _tray = new NotifyIcon();
            try { _tray.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); }
            catch { _tray.Icon = SystemIcons.Application; }
            _tray.Text = AppTitle;
            _tray.Visible = true;
            _tray.DoubleClick += delegate { ShowMe(); };

            var menu = new ContextMenu();
            menu.MenuItems.Add("显示主窗口", delegate { ShowMe(); });
            menu.MenuItems.Add("重启后端", delegate { Restart(_backend); });
            menu.MenuItems.Add("重启 AI 服务", delegate { Restart(_dsh); });
            menu.MenuItems.Add("打开网页版（独立窗口）", delegate { OpenWeb(); });
            menu.MenuItems.Add("关闭所有网页窗口", delegate { WebWindow.CloseAll(); });
            menu.MenuItems.Add("-");
            menu.MenuItems.Add("退出（停止服务）", delegate { RealExit(); });
            _tray.ContextMenu = menu;
        }

        private void ShowMe()
        {
            Show();
            WindowState = FormWindowState.Normal;
            BringToFront();
            Activate();
        }

        private void RealExit()
        {
            Close();
        }

        /// <summary>窗口最小化时按需隐藏到托盘（右上角 × 不在这里处理，它就是退出）。</summary>
        private void OnResize(object sender, EventArgs e)
        {
            if (WindowState == FormWindowState.Minimized)
            {
                if (_ckMinimize == null || !_ckMinimize.Checked) return;
                Hide();
                if (_tray != null)
                    _tray.ShowBalloonTip(2500, AppTitle, "已隐藏到托盘，双击图标可重新打开", ToolTipIcon.Info);
                return;
            }
            CaptureWindow();   // 仅内存记录，落盘在退出 / 保存时
        }

        /// <summary>把当前窗口大小 / 位置记进 settings.json（仅内存，不触发写盘）。</summary>
        private void CaptureWindow()
        {
            if (WindowState != FormWindowState.Normal) return;
            UserSettings.Current.Window = new WindowData
            {
                w = Width,
                h = Height,
                x = Location.X,
                y = Location.Y
            };
        }

        /// <summary>启动时按 settings.json 恢复窗口大小 / 位置（无记录则保留默认居中）。</summary>
        private void ApplySavedWindow()
        {
            var w = UserSettings.Current.Window;
            if (w != null && w.w.HasValue && w.h.HasValue)
            {
                Size = new Size(Math.Max(w.w.Value, MinimumSize.Width), Math.Max(w.h.Value, MinimumSize.Height));
                if (w.x.HasValue && w.y.HasValue)
                {
                    StartPosition = FormStartPosition.Manual;
                    Location = new Point(w.x.Value, w.y.Value);
                }
            }
        }

        /// <summary>生成一个「语义色」编辑按钮：点击打开取色器，确认后覆盖该色并即时换肤、落盘。</summary>
        private Button ColorPickButton(string name, string label)
        {
            var btn = MiniBtn(label, delegate
            {
                using (var dlg = new ColorDialog())
                {
                    dlg.Color = C.Get(name, Color.Black);
                    dlg.FullOpen = true;
                    if (dlg.ShowDialog(this) == DialogResult.OK)
                    {
                        C.SetOverride(name, dlg.Color);
                        ApplyTheme();
                        SyncUserSettings();
                        RefreshAppearanceButtons();
                    }
                }
            }, 88);
            try
            {
                btn.BackColor = C.Get(name, Color.Black);
                btn.ForeColor = (btn.BackColor.GetBrightness() > 0.5f) ? Color.Black : Color.White;
            }
            catch { }
            _appearanceSwatches.Add(new System.Collections.Generic.KeyValuePair<Button, string>(btn, name));
            return btn;
        }

        private void RefreshAppearanceButtons()
        {
            foreach (var kv in _appearanceSwatches)
            {
                try
                {
                    kv.Key.BackColor = C.Get(kv.Value, Color.Black);
                    kv.Key.ForeColor = (kv.Key.BackColor.GetBrightness() > 0.5f) ? Color.Black : Color.White;
                }
                catch { }
            }
        }

        /// <summary>右上角 × / 托盘「退出」：保存设置 → 按设置停止服务 → 关掉网页窗口 → 退出进程。</summary>
        private void OnFormClosing(object sender, FormClosingEventArgs e)
        {
            CaptureWindow();
            StockSessionSave();   // 退出前兜底记一次界面状态（低频）
            SaveSettingsQuiet();
            if (_ckStopOnExit != null && _ckStopOnExit.Checked)
            {
                if (_backend != null) _backend.Stop(delegate(string s) { });
                if (_dsh != null) _dsh.Stop(delegate(string s) { });
            }
            if (_tray != null) { _tray.Visible = false; _tray.Dispose(); }
            WebWindow.CloseAll();
        }

        private void Msg(string text)
        {
            MessageBox.Show(this, text);
        }

        private void SaveSettingsQuiet()
        {
            try
            {
                var dir = Path.GetDirectoryName(_settingsPath);
                if (!Directory.Exists(dir)) Directory.CreateDirectory(dir);
                var sb = new StringBuilder();
                sb.AppendLine("python=" + (_tbPython.Text ?? ""));
                sb.AppendLine("node=" + (_tbNode.Text ?? ""));
                sb.AppendLine("autostart=" + (_ckAutoStart.Checked ? "1" : "0"));
                sb.AppendLine("minimize=" + (_ckMinimize.Checked ? "1" : "0"));
                sb.AppendLine("stoponexit=" + (_ckStopOnExit.Checked ? "1" : "0"));
                sb.AppendLine("runonboot=" + (_ckRunOnBoot.Checked ? "1" : "0"));
                sb.AppendLine("theme=" + (_light ? "light" : "dark"));
                sb.AppendLine("scope_exclude=" + (_stScopeMask ?? ""));
                sb.AppendLine("chip_formula=" + (_cfgChipFormula ?? ""));
                sb.AppendLine("main_indicator=" + (_cfgMainIndicator ?? ""));
                sb.AppendLine("sub_indicator=" + (_cfgSubIndicator ?? ""));
                File.WriteAllText(_settingsPath, sb.ToString(), Encoding.UTF8);
                SyncUserSettings();
            }
            catch { }
        }

        /// <summary>把主题 / 路径 / 窗口 / 配色 / 密钥标记同步进 settings.json（不写密钥明文）。</summary>
        private void SyncUserSettings()
        {
            try
            {
                if (_tbPython != null) UserSettings.Current.EnvPython = _tbPython.Text ?? "";
                if (_tbNode != null) UserSettings.Current.EnvNode = _tbNode.Text ?? "";
                UserSettings.Current.Theme = _light ? "light" : "dark";
                UserSettings.DetectSecretStatus(_root);
                UserSettings.Save();
                if (_lbSecretState != null)
                    _lbSecretState.Text = "数据加密密钥：" + (UserSettings.Current.SecretStatus.data_secret ? "已配置" : "未配置")
                        + "；LLM 密钥：" + (UserSettings.Current.SecretStatus.llm_key ? "已配置" : "未配置");
            }
            catch { }
        }

        #endregion

        private void Ui(Action a)
        {
            if (IsDisposed) return;
            try
            {
                if (!InvokeRequired) { a(); return; }
                // 后台线程 → 回 UI 线程。⚠ 句柄未创建时 BeginInvoke 会**直接抛**
                //   （「在创建窗口句柄之前，不能在控件上调用 Invoke 或 BeginInvoke」），
                //   旧写法把它吞在 catch 里 → 回调丢失、界面永远停在初始状态。
                //   现在排队等句柄建好后补发（见 AsyncKit.QueueUiAction）。
                QueueUiAction(a);
            }
            catch { }
        }

        /// <summary>在工作线程里同步跑一段 UI 代码并拿返回值（弹确认框、读控件值）。</summary>
        private T UiSync<T>(Func<T> f)
        {
            if (IsDisposed) return default(T);
            try
            {
                if (InvokeRequired) return (T)Invoke(f);
                return f();
            }
            catch { return default(T); }
        }
    }
}
