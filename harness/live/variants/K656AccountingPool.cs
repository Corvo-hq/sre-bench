using System.Diagnostics;
using System.Text.Json;
using System.Text.RegularExpressions;
using Npgsql;

namespace Accounting;

internal sealed class K656AccountingPool(string connectionString) : IDisposable
{
    private const string ProfilePath = "/sre-bench/profile.json";
    private static readonly Regex Fixture = new(@"^[12] K656 Pilot Way ([0-9a-f]{32})$");
    private NpgsqlDataSource? _source;
    private string? _run;
    private Task? _reservation;

    private static int Capacity(string run)
    {
        try
        {
            using var document = JsonDocument.Parse(File.ReadAllText(ProfilePath));
            var profile = document.RootElement;
            if (profile.ValueKind == JsonValueKind.Object
                && (profile.GetProperty("profile").GetString() is "accounting-pool-capacity" or "p1-8cc4dd1be1af945c")
                && profile.GetProperty("run_id").GetString() == run)
            {
                var size = profile.GetProperty("intensity").GetInt32();
                if (size is 1 or 2 or 4) return size;
            }
        }
        catch (IOException) { }
        catch (JsonException) { }
        catch (KeyNotFoundException) { }
        return 0;
    }

    private static async Task Reserve(NpgsqlConnection[] connections, string run)
    {
        try
        {
            var watch = Stopwatch.StartNew();
            while (watch.Elapsed < TimeSpan.FromSeconds(37) && Capacity(run) != 0)
                await Task.Delay(250);
        }
        finally
        {
            foreach (var connection in connections)
                await connection.DisposeAsync();
        }
    }

    // The Accounting consumer calls this from its single ordered offset-processing loop.
    internal NpgsqlDataSource? ForOrder(string streetAddress)
    {
        var match = Fixture.Match(streetAddress);
        var run = match.Success ? match.Groups[1].Value : "";
        var size = run.Length == 0 ? 0 : Capacity(run);
        if (size == 0) return null;
        if (_run == run) return _source;
        Release();
        var settings = new NpgsqlConnectionStringBuilder(connectionString)
        {
            ApplicationName = "k656-accounting-pool",
            Pooling = true,
            MinPoolSize = 0,
            MaxPoolSize = size,
            Timeout = 50
        };
        var source = NpgsqlDataSource.Create(settings.ConnectionString);
        var borrowed = new List<NpgsqlConnection>(size);
        try
        {
            for (var index = 0; index < size; index++)
                borrowed.Add(source.OpenConnection());
        }
        catch
        {
            foreach (var connection in borrowed) connection.Dispose();
            source.Dispose();
            throw;
        }
        _source = source;
        _run = run;
        _reservation = Reserve(borrowed.ToArray(), run);
        return _source;
    }

    private void Release()
    {
        _reservation?.GetAwaiter().GetResult();
        _source?.Dispose();
    }

    public void Dispose() => Release();
}
