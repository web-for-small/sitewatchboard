<?php
// SiteWatchBoard: WordPress and server log figures of one website on a cPanel account. Read-only.
// Put it in ~/bin (not in a website folder). Needs WP-CLI on the server.
// Usage: php site-metrics.php <website folder> <log name|-> <dd/Mon/YYYY> <dd-Mon-YYYY>
if (PHP_SAPI !== 'cli' || $argc !== 5) { fwrite(STDERR, "usage: php site-metrics.php <folder> <log|-> <dd/Mon/YYYY> <dd-Mon-YYYY>\n"); exit(2); }
[$_, $dir, $logbase, $logday, $errday] = $argv;
$name = '#^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$#';
if (!preg_match($name, $dir) || strpos($dir, '..') !== false || ($logbase !== '-' && (!preg_match($name, $logbase) || strpos($logbase, '..') !== false))) { fwrite(STDERR, "folder or log name not allowed\n"); exit(2); }
$home = rtrim(getenv('HOME'), '/'); $root = "$home/$dir"; $out = ['docroot' => $dir];
if (!is_dir($root)) { fwrite(STDERR, "no such folder\n"); exit(3); }
$cli = '/usr/local/bin/wp';
foreach (["$home/bin/wp", '/usr/local/bin/wp', '/usr/bin/wp', "$home/wp-cli.phar"] as $c) { if (is_file($c)) { $cli = $c; break; } }
$wp = "cd " . escapeshellarg($root) . " && " . escapeshellarg(PHP_BINARY) . " " . escapeshellarg($cli) . " --skip-plugins --skip-themes 2>/dev/null";
function sh($c){ $o = shell_exec($c); return $o === null ? '' : trim($o); }
if (is_file("$root/wp-config.php")) {
  $out['wp'] = [
    'version'        => sh("$wp core version"),
    'php'            => PHP_VERSION,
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
    $types = array_column($cu, 'update_type');
    $out['wp']['core_update_type'] = in_array('minor', $types) ? 'minor' : 'major';
    $out['wp']['core_update_version'] = $cu[0]['version'];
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
// access log for yesterday
if (!isset($groups)) { $groups = []; $errsec = []; }
if ($logbase !== '-') {
  $req = $e5 = $e4 = $login = $xmlrpc = 0; $bytes = 0;
  $auth = ['login_posts' => 0, 'login_ok' => 0, 'login_blocked' => 0, 'register_posts' => 0, 'register_blocked' => 0, 'xmlrpc_posts' => 0];
  $ips = []; $hits = [];
  $mon = substr($errday, 3, 3); $yr = substr($errday, 7, 4);
  foreach (["$logbase-ssl_log", "$logbase"] as $f) {
    $srcs = ["compress.zlib://$home/logs/$f-$mon-$yr.gz", "$home/access-logs/$f"];
    foreach ($srcs as $p) {
      if (strpos($p, 'compress.zlib://') === 0 ? !is_file(substr($p, 16)) : !is_file($p)) continue;
      $fh = fopen($p, 'r'); if (!$fh) continue;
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
echo json_encode($out);
