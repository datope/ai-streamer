using System.IO;
using System.Text.Json;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace AiStreamerLauncher;

public sealed class StreamerOption
{
    public string Key { get; }          // unique pairing key (e.g. "gemini-antigravity")
    public string StreamerId { get; }   // gemini | claude | gpt | deepseek
    public string Provider { get; }     // backend provider id in llm_providers.py
    public string Name { get; }         // display title
    public string Subtitle { get; }     // voice + transport
    public string Badge { get; }        // CLI | API | TEST
    public string[] Models { get; }     // valid model variants for THIS pairing
    public ImageSource Logo { get; }
    public Brush Accent { get; }

    public StreamerOption(
        string key,
        string streamerId,
        string provider,
        string name,
        string subtitle,
        string badge,
        string asset,
        string accentHex,
        string[] models)
    {
        Key = key;
        StreamerId = streamerId;
        Provider = provider;
        Name = name;
        Subtitle = subtitle;
        Badge = badge;
        Models = models;
        Logo = LoadAsset(asset);
        var brush = new SolidColorBrush((Color)ColorConverter.ConvertFromString(accentHex));
        brush.Freeze();
        Accent = brush;
    }

    private static ImageSource LoadAsset(string file)
    {
        var img = new BitmapImage(new Uri($"pack://application:,,,/Assets/{file}", UriKind.Absolute));
        img.Freeze();
        return img;
    }
}

public sealed class LauncherSettings
{
    public string SelectedKey { get; set; } = "gemini-antigravity";
    public string SelectedModel { get; set; } = "gemini-4-hydrogen-medium";

    public bool AutoStartVm { get; set; } = false;
    public bool AutoStartObs { get; set; } = true;
    public bool AutoSetupObsScene { get; set; } = true;
    public bool AutoStartBrowser { get; set; } = true;
    public bool AutoOpenDashboard { get; set; } = true;
    public bool AutoStartTimer { get; set; } = false;

    public string VmName { get; set; } = "ai-streamer-vm";
    public string ObsExePath { get; set; } = @"C:\Program Files\obs-studio\bin\64bit\obs64.exe";
    public string YoutubeVideoId { get; set; } = "";
    public string DonationAlertsToken { get; set; } = "";

    // Strictly the exact provider+AI pairings from cs2-ai (plus Mock for offline dry-run)
    public static StreamerOption[] BuildOptions() =>
    [
        new(
            "gemini-antigravity", "gemini", "gemini",
            "Gemini (Antigravity)", "Голос Piper: irina · Live2D: March 7th", "CLI",
            "gemini.png", "#4285F4",
            ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-low", "gemini-4-neon-low", "gemini-4-hydrogen-high", "gemini-4-neon-medium"]
        ),
        new(
            "gemini-cursor", "gemini", "cursor-gemini",
            "Gemini (Cursor)", "Голос Piper: irina · Live2D: March 7th", "CLI",
            "gemini.png", "#4285F4",
            ["gemini-4-hydrogen", "gemini-4-neon"]
        ),
        new(
            "claude-cursor", "claude", "cursor-claude",
            "Claude (Cursor)", "Голос Piper: dmitri · Live2D: Кот · effort: low", "CLI",
            "claude.png", "#D97757",
            ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-4-6"]
        ),
        new(
            "claude-cli", "claude", "claude-cli",
            "Claude (Claude CLI)", "Голос Piper: dmitri · Live2D: Кот · effort: low", "CLI",
            "claude.png", "#D97757",
            ["claude-sonnet-5-5", "claude-haiku-5-5"]
        ),
        new(
            "gpt-codex", "gpt", "gpt",
            "ChatGPT (Codex CLI)", "Голос Piper: denis · Live2D: Alexia · effort: low", "CLI",
            "gpt.png", "#10A37F",
            ["gpt-6.1-terra", "gpt-6-luna", "gpt-6.1-sol"]
        ),
        new(
            "deepseek-api", "deepseek", "deepseek-api",
            "DeepSeek (API)", "Голос Piper: ruslan · Live2D: Рыба · effort: high", "API",
            "deepseek.png", "#4D6BFE",
            ["deepseek-flash", "deepseek-v4-pro"]
        ),
        new(
            "deepseek-harness", "deepseek", "deepseek-harness",
            "DeepSeek (Harness)", "Голос Piper: ruslan · Live2D: Рыба", "CLI",
            "deepseek.png", "#4D6BFE",
            ["deepseek-harness"]
        ),
        new(
            "mock-test", "gemini", "mock",
            "Тест без токенов (Mock)", "Офлайн-прогон OBS, Live2D и Piper", "TEST",
            "gemini.png", "#8B97AD",
            ["mock-streamer"]
        ),
    ];

    public static string FindProjectRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        for (int i = 0; i < 6 && dir != null; i++)
        {
            if (File.Exists(Path.Combine(dir.FullName, "src", "server.py")))
                return dir.FullName;
            dir = dir.Parent;
        }
        return AppContext.BaseDirectory;
    }

    public static LauncherSettings Load(string root)
    {
        var path = Path.Combine(root, "state", "launcher_settings.json");
        try
        {
            if (File.Exists(path))
            {
                var loaded = JsonSerializer.Deserialize<LauncherSettings>(File.ReadAllText(path));
                if (loaded != null) return loaded;
            }
        }
        catch { }

        var cfg = new LauncherSettings();
        if (!File.Exists(cfg.ObsExePath))
        {
            var alt = @"C:\Program Files (x86)\obs-studio\bin\64bit\obs64.exe";
            if (File.Exists(alt)) cfg.ObsExePath = alt;
        }
        return cfg;
    }

    public void Save(string root)
    {
        try
        {
            var path = Path.Combine(root, "state", "launcher_settings.json");
            Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            File.WriteAllText(path, JsonSerializer.Serialize(this, new JsonSerializerOptions { WriteIndented = true }));
        }
        catch { }
    }
}
