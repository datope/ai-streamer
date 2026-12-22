using System.ComponentModel;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;

namespace AiStreamerLauncher;

public partial class MainWindow : Window
{
    private readonly string _root;
    private readonly LauncherSettings _cfg;
    private readonly StreamerOption[] _options;
    private readonly StackRunner _runner;

    private StreamerOption _selected;
    private bool _loading = true;
    private bool _closing;

    public MainWindow()
    {
        InitializeComponent();
        _root = LauncherSettings.FindProjectRoot();
        _cfg = LauncherSettings.Load(_root);
        _options = LauncherSettings.BuildOptions();
        _selected = _options.FirstOrDefault(o => o.Key == _cfg.SelectedKey) ?? _options[0];
        _runner = new StackRunner(_root, AppendLog, UpdateStatus);

        StreamerList.ItemsSource = _options;
        ApplySelectedOption(_selected, _cfg.SelectedModel);

        ChkVm.IsChecked = false;
        ChkObs.IsChecked = _cfg.AutoStartObs;
        ChkBrowser.IsChecked = _cfg.AutoStartBrowser;
        ChkDashboard.IsChecked = _cfg.AutoOpenDashboard;
        ChkAutoTimer.IsChecked = _cfg.AutoStartTimer;
        TbYtId.Text = _cfg.YoutubeVideoId;
        TbDaToken.Text = _cfg.DonationAlertsToken;

        _loading = false;
        Closing += MainWindow_Closing;
        Loaded += MainWindow_Loaded;

        AppendLog($"[INIT] Проект: {_root}");
        AppendLog("[INIT] Режим без VM: изолированный Playwright Chromium (файловые диалоги заблокированы) + Live2D + Piper + OBS.");
        AppendLog("[INIT] Жми «ЗАПУСТИТЬ ВСЁ» — поднимется Playwright Chromium, OBS со сценой AI_Streamer и Пульт.");
    }

    private async void MainWindow_Loaded(object sender, RoutedEventArgs e)
    {
        try
        {
            var missing = await ColdStartChecker.CheckMissingAsync(_root);
            if (missing.Count == 0) return;

            var names = string.Join(", ", missing.Select(m => m.Name));
            AppendLog($"[SETUP] Не найдены компоненты: {names}");

            var picked = ColdStartChecker.PromptUserChoice(this, missing);
            if (picked.Count == 0)
            {
                AppendLog("[SETUP] Установка пропущена пользователем.");
                return;
            }

            BtnStart.IsEnabled = false;
            HeaderBadge.Text = "УСТАНОВКА...";
            try
            {
                await ColdStartChecker.InstallComponentsAsync(_root, picked, AppendLog);
            }
            finally
            {
                HeaderBadge.Text = "ГОТОВ";
                BtnStart.IsEnabled = true;
            }
        }
        catch (Exception ex)
        {
            AppendLog($"[SETUP] Ошибка проверки компонентов: {ex.Message}");
        }
    }

    private void ApplySelectedOption(StreamerOption opt, string? preferredModel = null)
    {
        _selected = opt;
        TitleLogo.Source = opt.Logo;
        SelectedLogo.Source = opt.Logo;
        SelectedName.Text = opt.Name;
        SelectedSubtitle.Text = opt.Subtitle;
        SelectedRole.Foreground = opt.Accent;

        ModelPillsPanel.Children.Clear();
        var chosenModel = (preferredModel != null && opt.Models.Contains(preferredModel))
            ? preferredModel
            : opt.Models[0];
        _cfg.SelectedModel = chosenModel;

        foreach (var model in opt.Models)
        {
            var rb = new RadioButton
            {
                Content = model,
                Tag = model,
                GroupName = "ModelVariant",
                Style = (Style)FindResource("PillRadio"),
                IsChecked = model == chosenModel,
            };
            rb.Checked += (_, _) =>
            {
                if (!_loading)
                {
                    _cfg.SelectedModel = model;
                    _cfg.Save(_root);
                }
            };
            ModelPillsPanel.Children.Add(rb);
        }
    }

    private LauncherSettings SaveAndGetConfig()
    {
        _cfg.SelectedKey = _selected.Key;
        _cfg.AutoStartVm = ChkVm.IsChecked == true;
        _cfg.AutoStartObs = ChkObs.IsChecked == true;
        _cfg.AutoStartBrowser = ChkBrowser.IsChecked == true;
        _cfg.AutoOpenDashboard = ChkDashboard.IsChecked == true;
        _cfg.AutoStartTimer = ChkAutoTimer.IsChecked == true;
        _cfg.YoutubeVideoId = TbYtId.Text.Trim();
        _cfg.DonationAlertsToken = TbDaToken.Text.Trim();
        _cfg.Save(_root);
        return _cfg;
    }

    // ALWAYS BeginInvoke (async) — eliminates any chance of UI deadlock!
    private void AppendLog(string line)
    {
        Dispatcher.BeginInvoke(() =>
        {
            var stamp = DateTime.Now.ToString("HH:mm:ss");
            TbLogs.AppendText($"[{stamp}] {line}{Environment.NewLine}");
            if (TbLogs.Text.Length > 75000)
                TbLogs.Text = TbLogs.Text[^50000..];
            TbLogs.ScrollToEnd();
        });
    }

    private void UpdateStatus(StackStatus st)
    {
        Dispatcher.BeginInvoke(() =>
        {
            var on = new SolidColorBrush(Color.FromRgb(0x22, 0xC5, 0x5E));
            var off = new SolidColorBrush(Color.FromRgb(0x47, 0x55, 0x69));
            LedServer.Fill = st.ServerRunning ? on : off;
            LedVm.Fill = st.VmRunning ? on : off;
            LedObs.Fill = st.ObsConnected ? on : off;
            LedBrowser.Fill = st.BrowserRunning ? on : off;

            HeaderBadge.Text = st.BadgeText;
            BtnStart.IsEnabled = !st.Busy && !st.ServerRunning;
            BtnStop.IsEnabled = !st.Busy && (st.ServerRunning || st.VmRunning || st.ObsConnected || st.BrowserRunning);
            BtnPanic.Content = st.PanicActive ? "Снять заглушку" : "Заглушка OBS";
        });
    }

    private void StreamerPicker_Click(object sender, RoutedEventArgs e)
    {
        StreamerList.SelectedItem = _selected;
        StreamerPopup.IsOpen = !StreamerPopup.IsOpen;
    }

    private void StreamerList_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_loading || StreamerList.SelectedItem is not StreamerOption opt) return;
        StreamerPopup.IsOpen = false;
        ApplySelectedOption(opt);
        SaveAndGetConfig();
    }

    private void Start_Click(object sender, RoutedEventArgs e)
    {
        var cfg = SaveAndGetConfig();
        _ = _runner.StartAllAsync(_selected, cfg);
    }

    private void Stop_Click(object sender, RoutedEventArgs e)
    {
        _ = _runner.StopAllAsync();
    }

    private void Panic_Click(object sender, RoutedEventArgs e)
    {
        _ = _runner.TogglePanicAsync();
    }

    private void SetupObs_Click(object sender, RoutedEventArgs e)
    {
        _ = _runner.SetupObsSceneAsync();
    }

    private void OpenDashboard_Click(object sender, RoutedEventArgs e) =>
        StackRunner.OpenUrl("http://127.0.0.1:8765/dashboard");

    private void ClearLogs_Click(object sender, RoutedEventArgs e) => TbLogs.Clear();

    private void Header_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (e.LeftButton == MouseButtonState.Pressed) DragMove();
    }

    private void Minimize_Click(object sender, RoutedEventArgs e) => WindowState = WindowState.Minimized;

    private void Close_Click(object sender, RoutedEventArgs e) => Close();

    private void MainWindow_Closing(object? sender, CancelEventArgs e)
    {
        SaveAndGetConfig();
        if (_runner.IsRunning && !_closing)
        {
            e.Cancel = true;
            _closing = true;
            IsEnabled = false;
            HeaderBadge.Text = "ЗАКРЫТИЕ...";
            _ = Task.Run(async () =>
            {
                try { await _runner.StopAllAsync().WaitAsync(TimeSpan.FromSeconds(4)); }
                catch { }
                Dispatcher.BeginInvoke(() => Application.Current.Shutdown());
            });
        }
    }
}
