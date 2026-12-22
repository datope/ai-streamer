using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;

namespace AiStreamerLauncher;

public sealed record MissingComponent(string Key, string Name, string Detail, bool Optional);

public static class ColdStartChecker
{
    public static string ResolvePythonExe(string root)
    {
        var venvPy = Path.Combine(root, ".venv", "Scripts", "python.exe");
        return File.Exists(venvPy) ? venvPy : "python";
    }

    public static async Task<List<MissingComponent>> CheckMissingAsync(string root)
    {
        var script = Path.Combine(root, "scripts", "setup_deps.py");
        if (!File.Exists(script)) return [];

        var psi = new ProcessStartInfo
        {
            FileName = ResolvePythonExe(root),
            Arguments = $"\"{script}\" --check --json",
            WorkingDirectory = root,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
        };
        psi.Environment["PYTHONUTF8"] = "1";

        using var proc = Process.Start(psi);
        if (proc == null) return [];
        var stdout = await proc.StandardOutput.ReadToEndAsync();
        await proc.WaitForExitAsync();

        var start = stdout.IndexOf('{');
        var end = stdout.LastIndexOf('}');
        if (start < 0 || end <= start) return [];

        using var doc = JsonDocument.Parse(stdout[start..(end + 1)]);
        if (!doc.RootElement.TryGetProperty("missing", out var arr) || arr.ValueKind != JsonValueKind.Array)
            return [];

        var list = new List<MissingComponent>();
        foreach (var el in arr.EnumerateArray())
        {
            var key = el.GetProperty("key").GetString() ?? "";
            var name = el.GetProperty("name").GetString() ?? key;
            var detail = el.TryGetProperty("detail", out var d) ? (d.GetString() ?? "") : "";
            var opt = el.TryGetProperty("optional", out var o) && o.ValueKind == JsonValueKind.True;
            if (!string.IsNullOrWhiteSpace(key))
                list.Add(new MissingComponent(key, name, detail, opt));
        }
        return list;
    }

    public static List<MissingComponent> PromptUserChoice(Window owner, List<MissingComponent> missing)
    {
        var names = string.Join(", ", missing.Select(m => m.Name));
        var details = string.Join("\n", missing.Select((m, i) => $"{i + 1}. {m.Name} — {m.Detail}"));

        string choice = "skip";
        var dlg = new Window
        {
            Title = "AI Streamer — Холодный запуск",
            Owner = owner,
            Width = 540,
            SizeToContent = SizeToContent.Height,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            ResizeMode = ResizeMode.NoResize,
            Background = new SolidColorBrush(Color.FromRgb(0x0F, 0x17, 0x2A)),
            Foreground = Brushes.White,
        };

        var rootPanel = new StackPanel { Margin = new Thickness(20) };
        rootPanel.Children.Add(new TextBlock
        {
            Text = $"У вас нет на компе: {names}.",
            FontSize = 15,
            FontWeight = FontWeights.SemiBold,
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 0, 0, 10),
        });
        rootPanel.Children.Add(new TextBlock
        {
            Text = details,
            FontSize = 12.5,
            Foreground = new SolidColorBrush(Color.FromRgb(0xCB, 0xD5, 0xE1)),
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 0, 0, 16),
        });
        rootPanel.Children.Add(new TextBlock
        {
            Text = "Скачать и установить недостающее?",
            FontSize = 13,
            Margin = new Thickness(0, 0, 0, 12),
        });

        var btnRow = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
        Button MakeBtn(string text, string tag, Color bg)
        {
            var b = new Button
            {
                Content = text,
                Padding = new Thickness(14, 8, 14, 8),
                Margin = new Thickness(8, 0, 0, 0),
                Background = new SolidColorBrush(bg),
                Foreground = Brushes.White,
                BorderThickness = new Thickness(0),
                Cursor = System.Windows.Input.Cursors.Hand,
            };
            b.Click += (_, _) => { choice = tag; dlg.DialogResult = true; dlg.Close(); };
            return b;
        }

        btnRow.Children.Add(MakeBtn("Скачать всё", "all", Color.FromRgb(0x25, 0x63, 0xEB)));
        btnRow.Children.Add(MakeBtn("Выбирать по одному", "one", Color.FromRgb(0x33, 0x41, 0x55)));
        btnRow.Children.Add(MakeBtn("Не качать", "skip", Color.FromRgb(0x47, 0x55, 0x69)));
        rootPanel.Children.Add(btnRow);
        dlg.Content = rootPanel;

        dlg.ShowDialog();

        if (choice == "all") return new List<MissingComponent>(missing);
        if (choice == "one")
        {
            var picked = new List<MissingComponent>();
            foreach (var m in missing)
            {
                var r = MessageBox.Show(
                    owner,
                    $"Скачать и установить «{m.Name}»?\n\n{m.Detail}",
                    "Выбор компонента",
                    MessageBoxButton.YesNo,
                    MessageBoxImage.Question);
                if (r == MessageBoxResult.Yes) picked.Add(m);
            }
            return picked;
        }
        return [];
    }

    public static async Task<bool> InstallComponentsAsync(
        string root,
        List<MissingComponent> items,
        Action<string> log)
    {
        if (items.Count == 0) return true;
        var script = Path.Combine(root, "scripts", "setup_deps.py");
        var keys = string.Join(",", items.Select(i => i.Key));
        log($"[SETUP] Устанавливаю: {string.Join(", ", items.Select(i => i.Name))} ...");

        var psi = new ProcessStartInfo
        {
            FileName = ResolvePythonExe(root),
            Arguments = $"\"{script}\" --install {keys}",
            WorkingDirectory = root,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
        };
        psi.Environment["PYTHONUTF8"] = "1";

        using var proc = Process.Start(psi);
        if (proc == null)
        {
            log("[SETUP] Не удалось запустить Python для установки.");
            return false;
        }

        proc.OutputDataReceived += (_, e) => { if (!string.IsNullOrWhiteSpace(e.Data)) log($"[SETUP] {e.Data}"); };
        proc.ErrorDataReceived += (_, e) => { if (!string.IsNullOrWhiteSpace(e.Data)) log($"[SETUP] {e.Data}"); };
        proc.BeginOutputReadLine();
        proc.BeginErrorReadLine();
        await proc.WaitForExitAsync();

        var ok = proc.ExitCode == 0;
        log(ok ? "[SETUP] Установка завершена успешно!" : $"[SETUP] Установка завершилась с кодом {proc.ExitCode}.");
        return ok;
    }
}
