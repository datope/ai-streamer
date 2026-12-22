using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Text.Json;

namespace AiStreamerLauncher;

public sealed class StackStatus
{
    public bool ServerRunning { get; set; }
    public bool VmRunning { get; set; }
    public bool ObsConnected { get; set; }
    public bool BrowserRunning { get; set; }
    public bool PanicActive { get; set; }
    public bool Busy { get; set; }
    public string BadgeText { get; set; } = "ГОТОВ";
}

public sealed class StackRunner
{
    private readonly string _root;
    private readonly Action<string> _log;
    private readonly Action<StackStatus> _onStatus;
    private readonly HttpClient _http = new() { Timeout = TimeSpan.FromSeconds(15) };

    private Process? _serverProc;
    private string? _activeVmName;
    private CancellationTokenSource? _cts;

    public StackStatus Status { get; } = new();
    public bool IsRunning => Status.ServerRunning || Status.VmRunning || Status.ObsConnected || Status.BrowserRunning;

    public StackRunner(string root, Action<string> log, Action<StackStatus> onStatus)
    {
        _root = root;
        _log = log;
        _onStatus = onStatus;
    }

    private void Notify() => _onStatus(Status);

    public Task StartAllAsync(StreamerOption opt, LauncherSettings cfg) => Task.Run(async () =>
    {
        if (Status.Busy || Status.ServerRunning)
        {
            _log("[INFO] Стек уже запущен.");
            return;
        }

        Status.Busy = true;
        Status.BadgeText = "ЗАПУСК...";
        Notify();

        _cts = new CancellationTokenSource();
        var ct = _cts.Token;

        try
        {
            cfg.AutoStartVm = false;
            cfg.Save(_root);
            _log($"[START] {opt.Name} · модель: {cfg.SelectedModel}");

            // 1. Start Python FastAPI + Piper + Orchestrator (direct local Playwright Chromium, no VM)
            StartPythonServer(opt, cfg);

            // 2. Wait for Python HTTP server
            _log("[WAIT] Жду сервер http://127.0.0.1:8765 ...");
            if (!await WaitForServerAsync(ct))
            {
                _log("[ERR] Сервер не ответил за 20с — смотри ошибки выше.");
                Status.BadgeText = "ОШИБКА";
                return;
            }
            _log("[OK] Сервер готов!");

            // 3. Launch isolated file-locked Playwright Chromium BEFORE OBS connects so OBS locks onto it cleanly
            if (cfg.AutoStartBrowser)
            {
                _log("[WEB] Запускаю изолированный Playwright Chromium (без доступа к файлам ПК)...");
                var ok = await PostAndCheckOkAsync("/api/browser/start", new { }, ct);
                Status.BrowserRunning = ok;
                Notify();
                _log(ok
                    ? "[OK] Playwright Chromium запущен (файловые диалоги и file:// заблокированы)!"
                    : "[WARN] Браузер не запустился — проверь логи сервера.");
            }

            // 4. Start OBS Studio & build deduplicated 5-layer AI_Streamer scene
            if (cfg.AutoStartObs)
            {
                StartObs(cfg.ObsExePath);
                _log("[OBS] Подключаюсь к OBS WebSocket и собираю чистую сцену AI_Streamer...");
                bool obsOk = false;
                for (int i = 0; i < 12; i++)
                {
                    ct.ThrowIfCancellationRequested();
                    obsOk = await PostAndCheckOkAsync("/api/obs/connect", new { }, ct);
                    if (obsOk) break;
                    await Task.Delay(1200, ct);
                }
                Status.ObsConnected = obsOk;
                Notify();
                _log(obsOk
                    ? "[OK] OBS подключён! Чистые 5 слоёв (Chromium + Звук + Оверлей + Live2D + Заглушка) готовы."
                    : "[WARN] OBS WebSocket не ответил — нажми «Собрать слои OBS» чуть позже.");
            }

            // 5. Open Director Dashboard
            if (cfg.AutoOpenDashboard)
            {
                OpenUrl("http://127.0.0.1:8765/dashboard");
            }

            // 6. Auto-start 90-min stream loop if enabled
            if (cfg.AutoStartTimer)
            {
                await PostAndCheckOkAsync("/api/stream/start", new { }, ct);
                _log("[LIVE] Таймер 90:00 запущен!");
            }

            Status.BadgeText = "РАБОТАЕТ";
            _log("[READY] Всё запущено без VM! Playwright Chromium, Live2D и Оверлей готовы в OBS.");
        }
        catch (OperationCanceledException)
        {
            Status.BadgeText = "ОСТАНОВЛЕН";
            _log("[INFO] Запуск отменён.");
        }
        catch (Exception ex)
        {
            Status.BadgeText = "ОШИБКА";
            _log($"[ERR] {ex.Message}");
        }
        finally
        {
            Status.Busy = false;
            Notify();
        }
    });

    private async Task<string> GetVmStateAsync(string vbox, string vmName, CancellationToken ct)
    {
        try
        {
            var info = await RunCmdAsync(vbox, $"showvminfo \"{vmName}\" --machinereadable", ct);
            foreach (var rawLine in info.Split('\n'))
            {
                var line = rawLine.Trim();
                if (line.StartsWith("VMState=", StringComparison.OrdinalIgnoreCase))
                {
                    return line["VMState=".Length..].Trim().Trim('"').ToLowerInvariant();
                }
            }
        }
        catch { }
        return "unknown";
    }

    private async Task<bool> StartVirtualBoxVmAsync(string vmName, CancellationToken ct)
    {
        var vbox = FindVBoxManage();
        if (string.IsNullOrEmpty(vbox))
        {
            _log("[WARN] VBoxManage.exe не найден — пропускаю запуск Linux VM.");
            return false;
        }
        var vboxDir = Path.GetDirectoryName(vbox)!;
        var vboxVmExe = Path.Combine(vboxDir, "VirtualBoxVM.exe");

        try
        {
            var state = await GetVmStateAsync(vbox, vmName, ct);

            // If VM is in the middle of shutting down from a previous stop, wait for it to finish cleanly
            if (state is "stopping" or "saving")
            {
                _log($"[VM] Виртуалка '{vmName}' ещё выключается ({state}) — жду завершения...");
                for (int i = 0; i < 16; i++)
                {
                    await Task.Delay(500, ct);
                    state = await GetVmStateAsync(vbox, vmName, ct);
                    if (state is "poweroff" or "aborted" or "saved") break;
                }
                if (state is "stopping" or "saving")
                {
                    try { await RunCmdAsync(vbox, $"controlvm \"{vmName}\" poweroff", ct); } catch { }
                    await Task.Delay(1200, ct);
                    state = await GetVmStateAsync(vbox, vmName, ct);
                }
            }

            if (state == "paused")
            {
                _log($"[VM] Снимаю виртуалку '{vmName}' с паузы...");
                try { await RunCmdAsync(vbox, $"controlvm \"{vmName}\" resume", ct); } catch { }
                state = await GetVmStateAsync(vbox, vmName, ct);
            }

            if (state == "running")
            {
                _activeVmName = vmName;
                Status.VmRunning = true;
                Notify();
                _log($"[VM] Виртуалка '{vmName}' уже запущена.");
                return true;
            }

            // Ensure USB 3.0 xHCI Tablet pointer & exact 16:9 1920x1080 1:1 capture (NO 16:10 maximized gutter, NO Scaled Mode!)
            try
            {
                await RunCmdAsync(vbox, $"modifyvm \"{vmName}\" --usb off --usbxhci on --mouse usbtablet --keyboard ps2", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" CustomVideoMode1 1920x1080x32", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/Scale", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/ScaleFactor 1", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/AutoresizeGuest false", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/MenuBar/Enabled false", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/StatusBar/Enabled false", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/LastGuestSizeHint 1920,1080", ct);
                await RunCmdAsync(vbox, $"setextradata \"{vmName}\" GUI/LastNormalWindowPosition 40,24,1280,720", ct);
            }
            catch { }

            // Launch visible VirtualBox VM window
            _log($"[VM] Запускаю Linux VM '{vmName}' (было состояние: {state})...");
            if (File.Exists(vboxVmExe))
            {
                Process.Start(new ProcessStartInfo
                {
                    FileName = vboxVmExe,
                    Arguments = $"--startvm \"{vmName}\"",
                    WorkingDirectory = vboxDir,
                    UseShellExecute = true,
                });
            }
            else
            {
                await RunCmdAsync(vbox, $"startvm \"{vmName}\" --type gui", ct);
            }

            // Verify VM actually reached running state (wait up to 8s)
            for (int i = 0; i < 16; i++)
            {
                await Task.Delay(500, ct);
                state = await GetVmStateAsync(vbox, vmName, ct);
                if (state == "running") break;
            }

            // Fallback: if VirtualBoxVM.exe didn't start it (e.g. stale state/lock), try VBoxManage startvm --type gui
            if (state != "running")
            {
                _log($"[VM] Повторный запуск через VBoxManage startvm (состояние: {state})...");
                try
                {
                    await RunCmdAsync(vbox, $"startvm \"{vmName}\" --type gui", ct);
                }
                catch (Exception ex)
                {
                    _log($"[WARN] VBoxManage startvm: {ex.Message}");
                }
                for (int i = 0; i < 16; i++)
                {
                    await Task.Delay(500, ct);
                    state = await GetVmStateAsync(vbox, vmName, ct);
                    if (state == "running") break;
                }
            }

            bool ok = state == "running";
            _activeVmName = vmName;
            Status.VmRunning = ok;
            Notify();
            _log(ok
                ? $"[OK] Окно VirtualBox '{vmName}' запущено!"
                : $"[ERR] Не удалось поднять VM '{vmName}' (текущее состояние: {state}).");
            return ok;
        }
        catch (Exception ex)
        {
            Status.VmRunning = false;
            Notify();
            _log($"[ERR] Ошибка запуска VM '{vmName}': {ex.Message}");
            return false;
        }
    }

    private async Task WatchVmLoopAsync(string vmName, CancellationToken ct)
    {
        var vbox = FindVBoxManage();
        if (string.IsNullOrEmpty(vbox)) return;

        while (!ct.IsCancellationRequested && Status.ServerRunning)
        {
            try
            {
                await Task.Delay(6000, ct);
                if (!Status.ServerRunning || Status.Busy) continue;
                var state = await GetVmStateAsync(vbox, vmName, ct);
                if (state is "poweroff" or "aborted")
                {
                    _log($"[VM] Виртуалка '{vmName}' упала ({state}) — перезапускаю автоматически...");
                    Status.VmRunning = false;
                    Notify();
                    if (await StartVirtualBoxVmAsync(vmName, ct))
                    {
                        if (await WaitForCdpAsync(ct))
                        {
                            await PostAndCheckOkAsync("/api/obs/setup_scene", new { }, ct);
                            var brOk = await PostAndCheckOkAsync("/api/browser/start", new { }, ct);
                            Status.BrowserRunning = brOk;
                            Notify();
                            _log("[VM] Виртуалка восстановлена, OBS и Playwright переподключены!");
                        }
                    }
                }
            }
            catch (OperationCanceledException) { break; }
            catch { }
        }
    }

    private async Task<bool> WaitForCdpAsync(CancellationToken ct)
    {
        for (int i = 0; i < 60; i++)
        {
            ct.ThrowIfCancellationRequested();
            try
            {
                using var resp = await _http.GetAsync("http://127.0.0.1:9222/json/version", ct);
                if (resp.IsSuccessStatusCode) return true;
            }
            catch { }
            await Task.Delay(1000, ct);
        }
        return false;
    }

    private void StartPythonServer(StreamerOption opt, LauncherSettings cfg)
    {
        var py = Path.Combine(_root, ".venv", "Scripts", "python.exe");
        if (!File.Exists(py)) py = "python";

        var psi = new ProcessStartInfo
        {
            FileName = py,
            Arguments = "-X utf8 -m uvicorn src.server:app --host 0.0.0.0 --port 8765",
            WorkingDirectory = _root,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
        };

        psi.Environment["PYTHONUNBUFFERED"] = "1";
        psi.Environment["ACTIVE_STREAMER"] = opt.StreamerId;
        psi.Environment["PROVIDER_OVERRIDE"] = opt.Provider;
        psi.Environment["BROWSER_CDP_URL"] = "";
        psi.Environment["PUBLIC_HOST"] = "127.0.0.1";

        switch (opt.Provider)
        {
            case "gemini":
                psi.Environment["ANTIGRAVITY_MODEL"] = cfg.SelectedModel;
                break;
            case "cursor-gemini":
                psi.Environment["CURSOR_GEMINI_MODEL"] = cfg.SelectedModel;
                break;
            case "cursor-claude":
                psi.Environment["CLAUDE_BACKEND"] = "cursor-claude";
                psi.Environment["CURSOR_CLAUDE_MODEL"] = cfg.SelectedModel;
                psi.Environment["CURSOR_CLAUDE_EFFORT"] = "low";
                break;
            case "claude-cli":
                psi.Environment["CLAUDE_BACKEND"] = "claude-cli";
                psi.Environment["CLAUDE_MODEL"] = cfg.SelectedModel;
                psi.Environment["CLAUDE_EFFORT"] = "low";
                break;
            case "gpt":
                psi.Environment["CODEX_MODEL"] = cfg.SelectedModel;
                psi.Environment["CODEX_EFFORT"] = "low";
                break;
            case "deepseek-harness":
                psi.Environment["DEEPSEEK_BACKEND"] = "harness";
                break;
            case "deepseek-api":
                psi.Environment["DEEPSEEK_BACKEND"] = "api";
                psi.Environment["DEEPSEEK_MODEL"] = cfg.SelectedModel;
                psi.Environment["DEEPSEEK_REASONING_EFFORT"] = "high";
                break;
        }

        if (!string.IsNullOrWhiteSpace(cfg.YoutubeVideoId))
            psi.Environment["YOUTUBE_VIDEO_ID"] = cfg.YoutubeVideoId.Trim();
        if (!string.IsNullOrWhiteSpace(cfg.DonationAlertsToken))
            psi.Environment["DONATIONALERTS_TOKEN"] = cfg.DonationAlertsToken.Trim();

        var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
        proc.OutputDataReceived += (_, e) => { if (!string.IsNullOrWhiteSpace(e.Data)) _log(e.Data); };
        proc.ErrorDataReceived += (_, e) => { if (!string.IsNullOrWhiteSpace(e.Data)) _log(e.Data); };
        proc.Exited += (_, _) =>
        {
            Status.ServerRunning = false;
            Status.BrowserRunning = false;
            Status.ObsConnected = false;
            if (!Status.Busy) Status.BadgeText = "ГОТОВ";
            Notify();
            _log("[SERVER] Python-сервер завершён.");
        };

        proc.Start();
        proc.BeginOutputReadLine();
        proc.BeginErrorReadLine();
        _serverProc = proc;
        Status.ServerRunning = true;
        Notify();
    }

    private void StartObs(string obsPath)
    {
        if (Process.GetProcessesByName("obs64").Length > 0)
        {
            _log("[OBS] OBS Studio уже открыт — подключаюсь.");
            return;
        }
        if (string.IsNullOrWhiteSpace(obsPath) || !File.Exists(obsPath))
        {
            _log($"[WARN] OBS не найден: {obsPath}");
            return;
        }
        try
        {
            // Clear OBS crash sentinel so it never pops up Safe Mode (which disables obs-websocket)
            var sentinelDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                "obs-studio", ".sentinel");
            if (Directory.Exists(sentinelDir))
            {
                foreach (var f in Directory.GetFiles(sentinelDir))
                {
                    try { File.Delete(f); } catch { }
                }
            }

            Process.Start(new ProcessStartInfo
            {
                FileName = obsPath,
                Arguments = "--disable-shutdown-check",
                WorkingDirectory = Path.GetDirectoryName(obsPath)!,
                UseShellExecute = false,
            });
            _log("[OBS] Запускаю OBS Studio (обычный режим с obs-websocket)...");
        }
        catch (Exception ex)
        {
            _log($"[ERR] Ошибка запуска OBS: {ex.Message}");
        }
    }

    public Task SetupObsSceneAsync() => Task.Run(async () =>
    {
        var ok = await PostAndCheckOkAsync("/api/obs/setup_scene", new { }, CancellationToken.None);
        Status.ObsConnected = ok;
        Notify();
        _log(ok ? "[OBS] Сцена AI_Streamer и все слои обновлены!" : "[WARN] OBS не отвечает (убедись, что стек запущен).");
    });

    public Task TogglePanicAsync() => Task.Run(async () =>
    {
        var next = !Status.PanicActive;
        var ok = await PostAndCheckOkAsync("/api/panic", new { enabled = next }, CancellationToken.None);
        if (ok)
        {
            Status.PanicActive = next;
            Notify();
            _log(next ? "[PANIC] ЗАГЛУШКА OBS ВКЛЮЧЕНА!" : "[PANIC] Заглушка снята.");
        }
    });

    public Task StopAllAsync() => Task.Run(async () =>
    {
        Status.Busy = true;
        Status.BadgeText = "ОСТАНОВКА...";
        Notify();
        _log("[STOP] Останавливаю сервер, браузер, OBS и Linux VM...");

        try { _cts?.Cancel(); } catch { }

        // 1. Politely stop browser & pause stream
        if (Status.ServerRunning)
        {
            using var stopCts = new CancellationTokenSource(1500);
            try { await PostAndCheckOkAsync("/api/stream/pause", new { }, stopCts.Token); } catch { }
            try { await PostAndCheckOkAsync("/api/browser/stop", new { }, stopCts.Token); } catch { }
        }

        // 2. Kill Python server process tree
        var srv = _serverProc;
        _serverProc = null;
        if (srv != null)
        {
            try
            {
                if (!srv.HasExited)
                {
                    srv.Kill(entireProcessTree: true);
                    srv.WaitForExit(2000);
                }
            }
            catch { }
            finally { srv.Dispose(); }
            _log("[STOP] Сервер и Playwright закрыты.");
        }

        // 3. Close OBS Studio cleanly
        try
        {
            var obsProcs = Process.GetProcessesByName("obs64");
            if (obsProcs.Length > 0)
            {
                foreach (var p in obsProcs)
                {
                    try { p.CloseMainWindow(); } catch { }
                }
                await Task.Delay(1400);
                foreach (var p in Process.GetProcessesByName("obs64"))
                {
                    try { if (!p.HasExited) p.Kill(entireProcessTree: true); } catch { }
                }
                _log("[STOP] OBS Studio закрыт.");
            }
        }
        catch { }

        // 4. Clean ACPI shutdown of VirtualBox Linux VM (with poweroff fallback so restart never races)
        var vm = _activeVmName;
        _activeVmName = null;
        if (!string.IsNullOrWhiteSpace(vm))
        {
            var vbox = FindVBoxManage();
            if (!string.IsNullOrEmpty(vbox))
            {
                try
                {
                    using var vmCts = new CancellationTokenSource(9000);
                    var st = await GetVmStateAsync(vbox, vm, vmCts.Token);
                    if (st is "running" or "paused")
                    {
                        await RunCmdAsync(vbox, $"controlvm \"{vm}\" acpipowerbutton", vmCts.Token);
                        _log($"[STOP] Выключаю Linux VM '{vm}'...");
                        for (int i = 0; i < 10; i++)
                        {
                            await Task.Delay(500, vmCts.Token);
                            st = await GetVmStateAsync(vbox, vm, vmCts.Token);
                            if (st is "poweroff" or "aborted") break;
                        }
                        if (st is not ("poweroff" or "aborted"))
                        {
                            await RunCmdAsync(vbox, $"controlvm \"{vm}\" poweroff", vmCts.Token);
                            await Task.Delay(800, vmCts.Token);
                        }
                        _log($"[STOP] Linux VM '{vm}' выключена.");
                    }
                }
                catch { }
            }
        }

        Status.ServerRunning = false;
        Status.VmRunning = false;
        Status.ObsConnected = false;
        Status.BrowserRunning = false;
        Status.PanicActive = false;
        Status.Busy = false;
        Status.BadgeText = "ГОТОВ";
        Notify();
        _log("[STOP] Всё успешно остановлено.");
    });

    private async Task<bool> WaitForServerAsync(CancellationToken ct)
    {
        for (int i = 0; i < 40; i++)
        {
            ct.ThrowIfCancellationRequested();
            try
            {
                using var resp = await _http.GetAsync("http://127.0.0.1:8765/api/status", ct);
                if (resp.IsSuccessStatusCode) return true;
            }
            catch { }
            await Task.Delay(500, ct);
        }
        return false;
    }

    private async Task<bool> PostAndCheckOkAsync(string path, object body, CancellationToken ct)
    {
        try
        {
            var json = JsonSerializer.Serialize(body);
            using var content = new StringContent(json, Encoding.UTF8, "application/json");
            using var resp = await _http.PostAsync("http://127.0.0.1:8765" + path, content, ct);
            if (!resp.IsSuccessStatusCode) return false;
            var txt = await resp.Content.ReadAsStringAsync(ct);
            using var doc = JsonDocument.Parse(txt);
            if (doc.RootElement.TryGetProperty("ok", out var okProp))
                return okProp.GetBoolean();
            return true;
        }
        catch
        {
            return false;
        }
    }

    private static async Task<string> RunCmdAsync(string exe, string args, CancellationToken ct)
    {
        var psi = new ProcessStartInfo
        {
            FileName = exe,
            Arguments = args,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        using var p = Process.Start(psi)!;
        var outTask = p.StandardOutput.ReadToEndAsync(ct);
        var errTask = p.StandardError.ReadToEndAsync(ct);
        await p.WaitForExitAsync(ct);
        var stdout = await outTask;
        var stderr = await errTask;
        if (p.ExitCode != 0 && !string.IsNullOrWhiteSpace(stderr))
            throw new InvalidOperationException(stderr.Trim());
        return stdout;
    }

    private static string FindVBoxManage()
    {
        foreach (var cand in new[]
        {
            @"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe",
            @"C:\Program Files (x86)\Oracle\VirtualBox\VBoxManage.exe",
        })
        {
            if (File.Exists(cand)) return cand;
        }
        return "";
    }

    public static void OpenUrl(string url)
    {
        try { Process.Start(new ProcessStartInfo { FileName = url, UseShellExecute = true }); }
        catch { }
    }
}
