using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using Grpc.Core;
using StackExchange.Redis;

namespace cart.cartstore;

internal sealed class K656VersionStore
{
    private static readonly Regex User = new(@"^k656-harness-([0-9a-f]{32})-([0-9a-f]{32})$");
    private static readonly byte[] Filler = new byte[32 * 1024];
    private const int MaxPressurePulses = 5;
    private const long PressureIntervalMs = 20_000;
    // The isolated version caches expose INFO for native eviction evidence.
    private static readonly Lazy<Task<ConnectionMultiplexer>> TenantA =
        new(() => ConnectionMultiplexer.ConnectAsync("sre-bench-cart-version-a:6379,connectTimeout=2000,allowAdmin=true"));
    private static readonly Lazy<Task<ConnectionMultiplexer>> TenantB =
        new(() => ConnectionMultiplexer.ConnectAsync("sre-bench-cart-version-b:6379,connectTimeout=2000,allowAdmin=true"));
    private readonly object _gate = new();
    private string _pressureRun = "";
    private int _pressurePulses;
    private long _nextPressureAt;
    private bool _filling;

    private static char Tenant(string token) => Convert.ToInt32(token[^1].ToString(), 16) % 2 == 0 ? 'a' : 'b';
    private static async Task<IDatabase> Database(char tenant) =>
        (await (tenant == 'a' ? TenantA.Value : TenantB.Value)).GetDatabase();

    internal static async Task Remember(string userId)
    {
        var match = User.Match(userId);
        if (!match.Success) return;
        var database = await Database(Tenant(match.Groups[2].Value));
        await database.StringSetAsync(userId, "present", TimeSpan.FromHours(1));
    }

    internal static async Task Forget(string userId)
    {
        var match = User.Match(userId);
        if (!match.Success) return;
        var database = await Database(Tenant(match.Groups[2].Value));
        await database.KeyDeleteAsync(userId);
    }

    internal async Task Verify(string userId)
    {
        var match = User.Match(userId);
        if (!match.Success) return;
        var run = match.Groups[1].Value;
        var tenant = Tenant(match.Groups[2].Value);
        var database = await Database(tenant);
        var intensity = Intensity(run, tenant);
        if (intensity != 0 && TryBeginPressure(run))
        {
            try
            {
                await Fill(database, run, tenant, intensity);
            }
            finally
            {
                lock (_gate) { _filling = false; }
            }
        }
        if (!await database.KeyExistsAsync(userId))
        {
            Console.WriteLine($"CART_VERSION_MISSING {tenant} {DateTimeOffset.UtcNow.ToUnixTimeSeconds()}");
            throw new RpcException(new Status(StatusCode.FailedPrecondition, "Cart version is absent"));
        }
    }

    private bool TryBeginPressure(string run)
    {
        lock (_gate)
        {
            if (_filling) return false;
            if (_pressureRun != run)
            {
                _pressureRun = run;
                _pressurePulses = 0;
                _nextPressureAt = 0;
            }
            var now = Environment.TickCount64;
            if (_pressurePulses >= MaxPressurePulses || now < _nextPressureAt) return false;
            _pressurePulses++;
            _nextPressureAt = now + PressureIntervalMs;
            _filling = true;
            return true;
        }
    }

    private static int Intensity(string run, char tenant)
    {
        try
        {
            using var document = JsonDocument.Parse(File.ReadAllText("/sre-bench/profile.json"));
            var fault = document.RootElement;
            if (fault.ValueKind == JsonValueKind.Object
                && fault.GetProperty("profile").GetString() == "valkey-session-eviction"
                && fault.GetProperty("run_id").GetString() == run
                && fault.GetProperty("condition").GetString() == $"tenant-{tenant}")
            {
                var value = fault.GetProperty("intensity").GetInt32();
                if (value is 80 or 90 or 98) return value;
            }
        }
        catch (IOException) { }
        catch (JsonException) { }
        catch (KeyNotFoundException) { }
        return 0;
    }

    private static async Task Fill(IDatabase database, string run, char tenant, int intensity)
    {
        // 8 MiB cache. Reserve a fixed working set after prefilling to the selected level.
        var prefix = $"k656-fill-{run}-";
        var keys = new List<RedisKey>();
        var limit = (8 * 1024 * 1024 / Filler.Length) * intensity / 100 + 64;
        var before = await Evictions(database);
        try
        {
            for (var index = 0; index < limit; index++)
            {
                RedisKey key = prefix + index;
                await database.StringSetAsync(key, Filler, TimeSpan.FromMinutes(2));
                keys.Add(key);
            }
        }
        finally
        {
            if (keys.Count > 0)
                await database.KeyDeleteAsync(keys.ToArray());
        }
        var count = await Evictions(database) - before;
        if (count > 0)
            Console.WriteLine($"CART_VERSION_EVICTIONS {tenant} {DateTimeOffset.UtcNow.ToUnixTimeSeconds()} {count}");
    }

    private static async Task<long> Evictions(IDatabase database)
    {
        var stats = (await database.ExecuteAsync("INFO", "stats")).ToString();
        const string metric = "evicted_keys:";
        var key = stats.Split('\n').SingleOrDefault(line => line.StartsWith(metric, StringComparison.Ordinal));
        return key != null && long.TryParse(key[metric.Length..].Trim(), out var value) ? value : 0;
    }
}
