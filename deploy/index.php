<?php
// Relais vers le serveur météo local : /meteo/?station=ID (station par défaut : /opt/meteo/meteo.conf).
// Si le service est arrêté, sert la dernière copie HTML enregistrée (html_dir dans meteo.conf).
$conf = @parse_ini_file('/opt/meteo/meteo.conf', true)['meteo'] ?? [];
$station = trim($_GET['station'] ?? '');
$units = $_GET['units'] ?? '';
$query = array_filter(['station' => $station, 'units' => $units], fn($v) => $v !== '');
$url = 'http://127.0.0.1:' . ($conf['port'] ?? 8765) . '/' . ($query ? '?' . http_build_query($query) : '');

$ctx = stream_context_create(['http' => ['timeout' => 30, 'ignore_errors' => true]]);
$body = @file_get_contents($url, false, $ctx);
$status = 502;
foreach ($http_response_header ?? [] as $h) {
    if (preg_match('#^HTTP/\S+\s+(\d{3})#', $h, $m)) {
        $status = (int)$m[1];
    }
}
if ($body !== false && $status === 200) {
    header('Content-Type: text/html; charset=utf-8');
    header('Cache-Control: public, max-age=60');
    echo $body;
    exit;
}

$dir = $conf['html_dir'] ?? '';
$st = strtoupper($station !== '' ? $station : ($conf['station'] ?? ''));
$un = $units !== '' ? $units : ($conf['units'] ?? 'm');
$copy = "$dir/{$st}_{$un}.html";
if ($body === false && $dir !== '' && preg_match('/^[A-Z0-9_-]{3,32}$/', $st) && in_array($un, ['m', 'e'], true) && is_readable($copy)) {
    header('Content-Type: text/html; charset=utf-8');
    header('X-Meteo-Source: copie du ' . date('c', filemtime($copy)));
    readfile($copy);
    exit;
}
http_response_code($body === false ? 502 : $status);
header('Content-Type: text/plain; charset=utf-8');
echo $body !== false ? $body : 'Service météo indisponible';
