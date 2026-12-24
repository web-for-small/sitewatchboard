<?php
// SiteWatchBoard: figures of the websites on a hosting account (WordPress, PHP errors, visits, disk). It only reads.
//
// Download this script in SiteWatchBoard under Hosting, because there it gets its private address (SEND_TO). Put it in the
// folder ~/bin, not in a website folder, and start it once a day with a cron job. It sends one report to SiteWatchBoard.
// The monitoring needs no login to this server. WordPress figures need WP-CLI on the server.
//
//   php sitewatchboard-report.php          measure everything and send the report
//   php sitewatchboard-report.php test     show the report instead of sending it
//   php site-metrics.php <folder> <log|-> <dd/Mon/YYYY> <dd-Mon-YYYY>     one website, for accounts that are read over SSH
const SEND_TO = '';
// Only without cPanel. Name the log files that hold yesterday, packed ones (.gz) too. For example: ['example.com' => ['folder' => '/var/www/example.com', 'logs' => ['/var/log/nginx/example.com.log']]]
const WEBSITES = [];

if (PHP_SAPI !== 'cli') { exit; }
$home = rtrim((string) getenv('HOME'), '/');

function stop($text, $code = 1) { fwrite(STDERR, "$text\n"); exit($code); }
function sh($c) { $o = shell_exec($c); return is_string($o) ? trim($o) : ''; }

/** The PHP program this website runs with. cPanel and CloudLinux write it into .htaccess. */
function php_for($root) {
  for ($d = $root; strlen($d) > 1; $d = dirname($d)) {
    if (preg_match_all('/^\s*AddHandler\s+\S*?(alt|ea)-php(\d)(\d)/mi', (string) @file_get_contents("$d/.htaccess"), $m)) {
      $n = end($m[2]) . end($m[3]);
      $php = strtolower(end($m[1])) === 'alt' ? "/opt/alt/php$n/usr/bin/php" : "/opt/cpanel/ea-php$n/root/usr/bin/php";
      if (is_executable($php)) return $php;
    }
  }
  return PHP_BINARY;
}

/** Log files of one cPanel website: this month so far, and what was already packed. */
function logs_of($name, $errday) {
  global $home;
  $month = substr($errday, 3); $files = [];
  foreach (["$name-ssl_log", $name] as $f) array_push($files, "$home/logs/$f-$month.gz", "$home/access-logs/$f");
  return $files;
}

/** Everything about one website. $root: its folder. $logs: log files. The days are yesterday as the two logs write it. */
function measure($root, $logs, $logday, $errday) {
  global $home;
  $out = []; $php = php_for($root);
  $cli = '/usr/local/bin/wp';
  foreach (["$home/bin/wp", '/usr/local/bin/wp', '/usr/bin/wp', "$home/wp-cli.phar"] as $c) { if (is_file($c)) { $cli = $c; break; } }
  $wp = "cd " . escapeshellarg($root) . " && " . escapeshellarg($php) . " " . escapeshellarg($cli) . " --skip-plugins --skip-themes 2>/dev/null";
  if (is_file("$root/wp-config.php")) {
    $out['wp'] = [
      'version'        => sh("$wp core version"),
      'php'            => sh(escapeshellarg($php) . " -r 'echo PHP_VERSION;'") ?: PHP_VERSION,
      'core_updates'   => 0, 'core_update_type' => null, 'core_update_version' => null,
      'plugin_updates' => 0, 'theme_updates' => 0, 'plugins_to_update' => [], 'themes_to_update' => [],
      'plugins_active' => (int) sh("$wp plugin list --status=active --format=count"),
      'admins'         => (int) sh("$wp user list --role=administrator --format=count"),
      'db_mb'          => (float) sh("$wp db size --size_format=mb"),
      'autoload_kb'    => (int) sh("$wp db query \"SELECT ROUND(SUM(LENGTH(option_value))/1024) FROM \$($wp db prefix)options WHERE autoload IN ('yes','on','auto','auto-on')\" --skip-column-names"),
      'core_modified'  => 0, 'core_missing' => 0,
    ];
    // Core: minor (security, should auto-install) vs major (manual) release
    $cu = json_decode(sh("$wp core check-update --force-check --format=json"), true) ?: [];
    $out['wp']['core_updates'] = count($cu);
    if ($cu) {
      $waiting = array_column($cu, 'version', 'update_type');
      $out['wp']['core_update_type'] = isset($waiting['minor']) ? 'minor' : 'major';
      $out['wp']['core_update_version'] = $waiting['minor'] ?? $cu[0]['version'];
    }
    // Fresh update data from wordpress.org (not the cached transient), then list what is waiting
    sh("$wp eval 'wp_update_plugins(); wp_update_themes();'");
    $pl = array_values(array_filter(explode("\n", sh("$wp plugin list --update=available --field=name"))));
    $th = array_values(array_filter(explode("\n", sh("$wp theme list --update=available --field=name"))));
    $out['wp']['plugin_updates'] = count($pl); $out['wp']['plugins_to_update'] = $pl;
    $out['wp']['theme_updates'] = count($th); $out['wp']['themes_to_update'] = $th;
    // Core integrity: count modified files + missing files (ignoring ones we delete on purpose when hardening)
    $harmless = ['readme.html', 'license.txt', 'wp-config-sample.php'];
    $sums = sh("$wp core verify-checksums 2>&1");
    foreach (explode("\n", $sums) as $l) {
      if (strpos($l, "Warning: File doesn't verify against checksum") !== false) $out['wp']['core_modified']++;
      elseif (preg_match("/File doesn't exist: (.+)$/", $l, $m) && !in_array(trim($m[1]), $harmless)) $out['wp']['core_missing']++;
    }
    $bad = $out['wp']['core_modified'] + $out['wp']['core_missing'];
    // null = could not be checked (no Success line and nothing wrong found)
    $out['wp']['core_checksums_ok'] = $bad ? false : (strpos($sums, 'Success') !== false || strpos($sums, "File doesn't exist") !== false ? true : null);
    $cron = json_decode(sh("$wp cron event list --fields=hook,next_run_gmt --format=json"), true) ?: [];
    $now = time(); $over = 0;
    foreach ($cron as $e) { if (strtotime($e['next_run_gmt'] . ' UTC') < $now - 3600) $over++; }
    $out['wp']['cron_overdue'] = $over;
    // registration: open sign-up + accounts created yesterday (spam that got through shows up here)
    $out['wp']['registration_open'] = sh("$wp option get users_can_register") === '1';
    $yd = date('Y-m-d', strtotime('yesterday'));
    $out['wp']['new_users'] = (int) sh("$wp db query \"SELECT COUNT(*) FROM \$($wp db prefix)users WHERE user_registered >= '$yd 00:00:00' AND user_registered < '$yd 23:59:59'\" --skip-column-names");
    // php errors written yesterday: count + grouped details (same message = one group)
    $el = "$root/error_log"; $fat = $all = 0; $groups = []; $errsec = [];
    if (is_file($el)) { foreach (new SplFileObject($el) as $l) {
      if (strpos($l, "[$errday") !== 0) continue;
      $all++; $isf = stripos($l, 'Fatal') !== false; if ($isf) $fat++;
      $t = substr($l, 13, 8);                               // HH:MM:SS (UTC)
      $msg = trim(preg_replace('/^\[[^\]]+\]\s*/', '', $l));
      $msg = str_replace("$root/", '', $msg);
      $key = preg_replace('/\b\d+\b/', 'N', $msg);           // "Undefined array key 7" == "... key 3"
      if (!isset($groups[$key])) $groups[$key] = ['msg' => mb_substr($key, 0, 220), 'n' => 0, 'first' => $t, 'last' => $t, 'fatal' => $isf, 'times' => []];
      $groups[$key]['n']++; $groups[$key]['last'] = $t;
      if (!in_array($t, $groups[$key]['times'])) $groups[$key]['times'][] = $t;
      $errsec[$t] = true;
    } }
    $out['php_errors'] = $all; $out['php_fatals'] = $fat;
    usort($groups, fn($a, $b) => ($b['fatal'] <=> $a['fatal']) ?: ($b['n'] <=> $a['n']));
    $groups = array_slice($groups, 0, 8);
    foreach ($groups as &$gr) { $gr['events'] = count($gr['times']); $gr['times'] = array_slice($gr['times'], 0, 6); $gr['requests'] = []; } unset($gr);
  }
  // access logs of yesterday
  if (!isset($groups)) { $groups = []; $errsec = []; }
  if ($logs) {
    $req = $e5 = $e4 = $login = $xmlrpc = 0; $bytes = 0;
    $auth = ['login_posts' => 0, 'login_ok' => 0, 'login_blocked' => 0, 'register_posts' => 0, 'register_blocked' => 0, 'xmlrpc_posts' => 0];
    $ips = []; $hits = [];
    foreach ($logs as $f) {
      if (is_file($f) && ($fh = @fopen(substr($f, -3) === '.gz' ? "compress.zlib://$f" : $f, 'r'))) {
        while (($l = fgets($fh)) !== false) {
          if (strpos($l, "[$logday:") === false || strpos($l, 'SiteWatchBoard/') !== false) continue;
          $req++;
          if (preg_match('/" (\d{3}) (\d+|-)/', $l, $m)) { if ($m[1][0] === '5') $e5++; elseif ($m[1][0] === '4') $e4++; $bytes += (int) $m[2]; }
          if (strpos($l, 'wp-login.php') !== false) $login++;
          if (strpos($l, 'xmlrpc.php') !== false) $xmlrpc++;
          if (!preg_match('/^(\S+) \S+ \S+ \[[^:]+:(\d\d:\d\d:\d\d) ([+-]\d{4})\] "(\S+) (\S+)[^"]*" (\d{3})/', $l, $a)) continue;
          [, $ip, $tm, $tz, $meth, $path, $st] = $a; $blocked = in_array($st, ['403', '429', '503']);
          if ($meth === 'POST' && strpos($path, '/wp-login.php') === 0) {
            $ips[$ip] = ($ips[$ip] ?? 0) + 1;
            if (strpos($path, 'action=register') !== false) { $auth['register_posts']++; if ($blocked) $auth['register_blocked']++; }
            else { $auth['login_posts']++; if ($st === '302') $auth['login_ok']++; elseif ($blocked) $auth['login_blocked']++; }
          }
          if ($meth === 'POST' && strpos($path, '/xmlrpc.php') === 0) { $auth['xmlrpc_posts']++; $ips[$ip] = ($ips[$ip] ?? 0) + 1; }
          // which page was requested in the same second as a PHP error (server logs are UTC here)
          if ($tz === '+0000' && isset($errsec[$tm]) && !preg_match('/\.(css|js|png|jpe?g|gif|webp|svg|woff2?|ico)(\?|$)/', $path)) $hits[$tm][] = "$meth " . mb_substr($path, 0, 120) . " ($st)";
        }
        fclose($fh);
      }
    }
    arsort($ips);
    $auth['unique_ips'] = count($ips);
    $auth['top_ips'] = array_map(fn($k, $v) => [$k, $v], array_slice(array_keys($ips), 0, 5), array_slice(array_values($ips), 0, 5));
    $out['log'] = ['requests' => $req, 'http_5xx' => $e5, 'http_4xx' => $e4, 'mb' => round($bytes / 1048576, 1), 'wp_login_hits' => $login, 'xmlrpc_hits' => $xmlrpc, 'auth' => $auth];
    foreach ($groups as &$gr) { foreach ($gr['times'] as $t) { foreach ($hits[$t] ?? [] as $h) { if (!in_array($h, $gr['requests'])) $gr['requests'][] = $h; } } $gr['requests'] = array_slice($gr['requests'], 0, 4); } unset($gr);
  }
  if ($groups) $out['php_error_groups'] = $groups;
  if (isset($out['wp']) && $out['wp']['version'] === '') unset($out['wp']);   // WP-CLI is missing or does not work here
  return $out;
}

/** Disk use of the account: from cPanel, or of the whole disk. */
function account() {
  global $home;
  $data = array_column(json_decode(sh('uapi --output=json ResourceUsage get_usages 2>/dev/null'), true)['result']['data'] ?? [], null, 'id');
  if (isset($data['disk_usage']['usage'])) {
    // cPanel adds a cached database total that can be out of date, so the real sizes are used instead
    $real = array_sum(array_column(json_decode(sh('uapi --output=json Mysql list_databases 2>/dev/null'), true)['result']['data'] ?? [], 'disk_usage'));
    $used = $data['disk_usage']['usage'] - ($data['cachedmysqldiskusage']['usage'] ?? 0) + $real; $most = $data['disk_usage']['maximum'] ?? 0;
    return ['disk_gb' => round($used / 1e9, 2), 'disk_pct' => $most ? round(100 * $used / $most, 1) : null, 'files' => (int) ($data['filesusage']['usage'] ?? 0), 'db_mb' => round($real / 1e6)];
  }
  $most = @disk_total_space($home ?: '/'); $free = @disk_free_space($home ?: '/');
  return $most ? ['disk_gb' => round(($most - $free) / 1e9, 2), 'disk_pct' => round(100 * ($most - $free) / $most, 1)] : [];
}

/** All websites of this account: [[domains, folder, log files], ...] */
function websites($errday) {
  $found = [];
  foreach (WEBSITES as $domain => $w) $found[] = [[$domain, "www.$domain"], $w['folder'], $w['logs'] ?? []];
  if ($found) return $found;
  $d = json_decode(sh('uapi --output=json DomainInfo domains_data 2>/dev/null'), true)['result']['data'] ?? [];
  foreach (array_merge([$d['main_domain'] ?? []], $d['addon_domains'] ?? [], $d['sub_domains'] ?? []) as $w) {
    if (empty($w['documentroot']) || !is_dir($w['documentroot'])) continue;
    $names = array_filter(array_merge([$w['domain'], $w['servername'] ?? ''], explode(' ', $w['serveralias'] ?? '')), fn($n) => $n !== '' && strpos($n, 'mail.') !== 0);
    $found[] = [array_values(array_unique($names)), $w['documentroot'], logs_of($w['servername'] ?? $w['domain'], $errday)];
  }
  return $found;
}

function send($report) {
  if (!preg_match('#^(https://|http://(127\.0\.0\.1|localhost)[:/])#', SEND_TO)) stop('SEND_TO must be an address that starts with https://');
  $json = json_encode($report, JSON_INVALID_UTF8_SUBSTITUTE);
  for ($try = 1; ; $try++) {
    if (function_exists('curl_init')) {
      $c = curl_init(SEND_TO);
      curl_setopt_array($c, [CURLOPT_POST => true, CURLOPT_POSTFIELDS => $json, CURLOPT_HTTPHEADER => ['Content-Type: application/json'], CURLOPT_USERAGENT => 'SiteWatchBoard-report', CURLOPT_RETURNTRANSFER => true, CURLOPT_TIMEOUT => 60]);
      $text = curl_exec($c); $why = curl_error($c); $code = (int) curl_getinfo($c, CURLINFO_HTTP_CODE);
    } else {
      $text = @file_get_contents(SEND_TO, false, stream_context_create(['http' => ['method' => 'POST', 'content' => $json, 'header' => "Content-Type: application/json\r\nUser-Agent: SiteWatchBoard-report", 'timeout' => 60, 'ignore_errors' => true, 'follow_location' => 0]]));
      $why = error_get_last()['message'] ?? ''; $code = preg_match('#^HTTP/\S+ (\d+)#', $http_response_header[0] ?? '', $m) ? (int) $m[1] : 0;
    }
    $answer = json_decode((string) $text, true);
    if ($code === 200 && !empty($answer['ok'])) return $answer['msg'] ?? 'Report sent';
    if ($try === 3 || ($code >= 400 && $code < 500 && $code !== 429)) stop('The report was not accepted: ' . ($answer['msg'] ?? ($code ? "HTTP $code" : $why)));
    sleep(30);
  }
}

// ---------- start ----------
if ($argc === 5) {
  [$_, $dir, $logbase, $logday, $errday] = $argv;
  $name = '#^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$#';
  if (!preg_match($name, $dir) || strpos($dir, '..') !== false || ($logbase !== '-' && (!preg_match($name, $logbase) || strpos($logbase, '..') !== false))) stop('folder or log name not allowed', 2);
  if (!is_dir("$home/$dir")) stop('no such folder', 3);
  echo json_encode(['docroot' => $dir] + measure("$home/$dir", $logbase === '-' ? [] : logs_of($logbase, $errday), $logday, $errday), JSON_INVALID_UTF8_SUBSTITUTE);
  exit;
}
$test = ($argv[1] ?? '') === 'test';
if ($argc > 2 || ($argc === 2 && !$test)) stop('usage: php sitewatchboard-report.php [test]', 2);
if (SEND_TO === '' && !$test) stop('Download this script in SiteWatchBoard under Hosting. There it gets its private address.', 2);
$time = strtotime('yesterday'); $logday = date('d/M/Y', $time); $errday = date('d-M-Y', $time);
$report = ['schema' => 1, 'day' => date('Y-m-d', $time), 'account' => account(), 'sites' => []];
foreach (websites($errday) as [$domains, $folder, $logs]) $report['sites'][] = ['domains' => $domains] + measure($folder, $logs, $logday, $errday);
if (!$report['sites']) fwrite(STDERR, "No websites found. Without cPanel, write them into WEBSITES at the top of this script.\n");
if ($test) { echo json_encode($report, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE), "\n"; exit; }
$answer = send($report);
if (function_exists('stream_isatty') && stream_isatty(STDOUT)) echo "$answer\n";   // silent in a cron job
