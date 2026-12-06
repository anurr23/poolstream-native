<?php
declare(strict_types=1);

class RelayService
{
    private static ?string $pythonBin = null;

    private static function findPython(): ?string
    {
        if (self::$pythonBin !== null) {
            return self::$pythonBin;
        }

        // ponytail: Windows tries 'py' / 'python' first so WindowsApps python3.exe stub does not shadow real Python
        $candidates = PHP_OS_FAMILY === 'Windows'
            ? ['py', 'python', 'python3']
            : ['python3', 'python'];
        $nullDev = PHP_OS_FAMILY === 'Windows' ? 'nul' : '/dev/null';

        foreach ($candidates as $candidate) {
            $out = [];
            $code = 1;
            @exec(escapeshellcmd($candidate) . ' -c "import sys" 2>' . $nullDev, $out, $code);
            if ($code === 0) {
                self::$pythonBin = $candidate;
                return $candidate;
            }
        }

        return null;
    }

    private static function bridgeUrl(): ?string
    {
        $configured = function_exists('env') ? trim((string) env('RELAY_BRIDGE_URL', '')) : '';
        if ($configured !== '') {
            return rtrim($configured, '/');
        }

        // ponytail: inside Linux container (e.g. Docker php-apache on Windows), USB HID lives on host
        if (PHP_OS_FAMILY !== 'Windows' && !file_exists('/dev/hidraw0')) {
            return 'http://host.docker.internal:18080';
        }

        return null;
    }

    private static function sendViaBridge(string $baseUrl, int $channel, string $state): bool
    {
        $payload = json_encode(['channel' => $channel, 'state' => $state]);
        $ctx = stream_context_create([
            'http' => [
                'method' => 'POST',
                'header' => "Content-Type: application/json\r\nContent-Length: " . strlen((string) $payload) . "\r\n",
                'content' => (string) $payload,
                'timeout' => 2.5,
                'ignore_errors' => true,
            ],
        ]);
        $raw = @file_get_contents($baseUrl . '/relay', false, $ctx);
        if ($raw === false) {
            error_log('[RelayService] Bridge unreachable at ' . $baseUrl . '/relay');
            return false;
        }
        $data = json_decode($raw, true);
        if (!is_array($data) || empty($data['ok'])) {
            error_log('[RelayService] Bridge error: ' . ($data['error'] ?? $raw));
            return false;
        }
        return true;
    }

    public static function control(int $channel, string $state): void
    {
        if ($channel <= 0) {
            return;
        }

        $bridgeUrl = self::bridgeUrl();
        if ($bridgeUrl !== null) {
            self::sendViaBridge($bridgeUrl, $channel, $state);
            return;
        }

        $script = APP_ROOT . '/services/relay_controller.py';
        if (!is_file($script)) {
            return;
        }

        $python = self::findPython();
        if ($python === null) {
            error_log('[RelayService] Python executable not found.');
            return;
        }

        $cmd = escapeshellcmd($python)
            . ' ' . escapeshellarg($script)
            . ' ' . escapeshellarg((string) $channel)
            . ' ' . escapeshellarg($state)
            . ' 2>&1';
        $output = [];
        $exitCode = 0;
        @exec($cmd, $output, $exitCode);
        if ($exitCode !== 0) {
            error_log('[RelayService] Relay command failed (' . $exitCode . '): ' . implode(' | ', $output));
        }
    }

    public static function setLight(array $table, bool $on): void
    {
        execute_sql('UPDATE tables SET is_light_on = :is_light_on, updated_at = NOW() WHERE id = :id', [
            ':id' => $table['id'],
            ':is_light_on' => $on ? 1 : 0,
        ]);
        self::control((int) ($table['relay_channel'] ?? 0), $on ? 'on' : 'off');
    }

    public static function toggle(array $table): bool
    {
        $on = !(bool) ($table['is_light_on'] ?? false);
        self::setLight($table, $on);
        return $on;
    }
}
