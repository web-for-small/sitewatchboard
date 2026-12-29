<?php
// Tests of the WordPress plugin without WordPress: php tests/connector.php
error_reporting(-1);
set_error_handler(function ($n, $text, $file, $line) { if (error_reporting() & $n) { echo "NOTICE $text in $file:$line\n"; exit(1); } return true; });
define('ABSPATH', sys_get_temp_dir() . '/swb-' . getmypid() . '/'); define('DAY_IN_SECONDS', 86400); define('WP_PLUGIN_DIR', ABSPATH . 'wp-content/plugins');
mkdir(WP_PLUGIN_DIR . '/good/sub', 0777, true); mkdir(ABSPATH . 'wp-content/uploads/2026', 0777, true); mkdir(ABSPATH . 'wp-admin');
register_shutdown_function(function () { exec('rm -rf ' . escapeshellarg(ABSPATH)); });
class WP_Error { public $status; function __construct($a, $b, $c) { $this->status = $c['status']; } }
class WP_REST_Request { public $h, $b; function __construct($h = [], $b = '') { $this->h = $h; $this->b = $b; } function get_header($n) { return $this->h[$n] ?? null; } function get_body() { return $this->b; } }
$options = ['sitewatchboard_secret' => str_repeat('s', 64)]; $transients = []; $web = []; $asked = []; $plugins = [];
function add_action() {} function add_filter() {} function register_activation_hook() {} function register_deactivation_hook() {} function plugin_basename($f) { return $f; }
function get_option($n, $d = false) { global $options; return $options[$n] ?? $d; }
function update_option($n, $v) { global $options; $options[$n] = $v; }
function get_transient($n) { global $transients; return $transients[$n] ?? false; }
function set_transient($n, $v) { global $transients; $transients[$n] = $v; }
function get_site_transient($n) { return (object) ['last_checked' => time(), 'response' => [], 'no_update' => ['good/good.php' => (object) ['id' => 'w.org/plugins/good', 'slug' => 'good']]]; }
function get_plugins() { global $plugins; return $plugins; }
function wp_upload_dir() { return ['basedir' => ABSPATH . 'wp-content/uploads']; }
function wp_remote_get($url) { global $web, $asked; $asked[] = $url; foreach ($web as $part => $answer) { if (strpos($url, $part) !== false) return $answer; } return new WP_Error('', '', ['status' => 0]); }
function is_wp_error($x) { return $x instanceof WP_Error; } function wp_remote_retrieve_response_code($r) { return $r[0]; } function wp_remote_retrieve_body($r) { return json_encode($r[1]); }
require dirname(__DIR__) . '/connectors/sitewatchboard-connector/sitewatchboard-connector.php';
$call = Closure::bind(function ($name, ...$args) { return SiteWatchBoard_Connector::$name(...$args); }, null, 'SiteWatchBoard_Connector');
Closure::bind(function () { self::$deadline = microtime(true) + 60; }, null, 'SiteWatchBoard_Connector')();
$tests = 0;
function same($got, $want, $what) { global $tests; $tests++; if ($got !== $want) { echo "WRONG $what\n  got  " . json_encode($got) . "\n  want " . json_encode($want) . "\n"; exit(1); } }

// ---------- waiting WordPress versions, as wordpress.org offers them ----------
$offer = fn($list) => array_map(fn($o) => (object) array_combine(['response', 'version'], explode(' ', $o)), $list);
$all = $offer(['upgrade 7.2', 'upgrade 7.2', 'autoupdate 7.2', 'autoupdate 7.1.5']);
$want = fn($n, $type, $v) => ['core_updates' => $n, 'core_update_type' => $type, 'core_update_version' => $v];
same($call('core_update', $all, '7.1.1'), $want(2, 'minor', '7.1.5'), 'security release beside a big one');
same($call('core_update', $all, '7.1.5'), $want(1, 'major', '7.2'), 'only the big release');
same($call('core_update', $all, '7.0'), $want(1, 'major', '7.2'), 'two branches behind');
same($call('core_update', $offer(['latest 7.2']), '7.2'), $want(0, null, null), 'up to date');

// ---------- the signature: WordPress asks twice per request ----------
$_SERVER['REMOTE_ADDR'] = '192.0.2.1';
$sign = function ($t) { return new WP_REST_Request(['x_swb_time' => (string) $t, 'x_swb_sig' => hash_hmac('sha256', "$t\nPOST\n/sitewatchboard/v1/health", str_repeat('s', 64))]); };
$start = time() - 60;        // one fixed time: the second may change during the test
for ($i = 0; $i < 30; $i++) { $r = $sign($start + $i); same($call('authorize', $r), true, "request $i"); same($call('authorize', $r), true, "request $i, asked again"); }
same($call('authorize', $sign($start))->status, 404, 'a signature works once');
$transients = [];
if (time() % 60 > 50) sleep(61 - time() % 60);        // wrong tries are counted per minute
for ($i = 1; $i <= 20; $i++) { $r = new WP_REST_Request(); same($call('authorize', $r)->status, 404, "wrong try $i"); $call('authorize', $r); }
same($call('authorize', new WP_REST_Request())->status, 429, 'locked after 20 wrong tries');

// ---------- the test email ----------
$transients = []; $mails = []; $mail_works = true; $hooks = [];
function do_action() {} function nocache_headers() {} function rest_ensure_response($d) { return $d; } function home_url($p) { return 'https://shop.example' . $p; } function remove_action() { global $hooks; array_pop($hooks); }
function is_email($a) { return filter_var($a, FILTER_VALIDATE_EMAIL); }
function wp_mail($to, $subject, $text) { global $mails, $mail_works; $mails[] = [$to, $subject]; if (!$mail_works) throw new Exception('SMTP connect() failed'); return true; }
$ask = function ($body, $signed = null) use ($call) { static $n = 0; $n++; $t = time() - 90 + $n; $r = new WP_REST_Request(['x_swb_time' => (string) $t, 'x_swb_sig' => hash_hmac('sha256', "$t\nPOST\n/sitewatchboard/v1/mail-test\n" . ($signed ?? $body), str_repeat('s', 64))], $body);
  $ok = $call('authorize_mail', $r); return true === $ok ? @$call('mail_test', $r) : $ok; };
$body = json_encode(['to' => 'box@example.com', 'code' => str_repeat('a1', 8)]);
same($ask($body), ['sent' => true, 'error' => ''], 'sent'); same($mails, [['box@example.com', 'SiteWatchBoard test ' . str_repeat('a1', 8)]], 'one email with the code');
same($ask(str_replace('box@', 'other@', $body), $body)->status, 404, 'the address is part of the signature');
$t = time(); same($call('authorize_mail', $sign($t))->status, 404, 'a signature for the health data sends no email');
foreach (['', '[]', '"x"', '{"to":"box@example.com"}', '{"to":["a"],"code":"' . str_repeat('a1', 8) . '"}', '{"to":"no address","code":"' . str_repeat('a1', 8) . '"}', '{"to":"box@example.com","code":"BUY NOW"}'] as $wrong) same($ask($wrong)->status, 400, "refused: $wrong");
same(count($mails), 1, 'still one email'); $mail_works = false; same($ask($body), ['sent' => false, 'error' => 'SMTP connect() failed'], 'the reason is told'); $mail_works = true;
for ($i = 3; $i <= 10; $i++) $ask($body); same($ask($body)->status, 429, 'ten a day'); same(count($mails), 10, 'and not more'); $transients = [];

// ---------- PHP errors ----------
$log = ABSPATH . 'error_log'; $y = gmdate('d-M-Y', time() - 86400);
ini_set('log_errors', '1'); ini_set('error_log', ''); same($call('error_log_summary'), null, 'the log is somewhere else: not known');
ini_set('error_log', 'error_log'); same($call('error_log_summary')['all'], 0, 'no log file yet: no errors');
ini_set('log_errors', '0'); same($call('error_log_summary'), null, 'PHP writes no log: not known'); ini_set('log_errors', '1');
file_put_contents($log, "[$y 01:00:00 UTC] PHP Warning:  key 7\n[$y 01:00:01 UTC] PHP Warning:  key 8\n[$y 02:00:00 UTC] PHP Fatal error:  x\n[" . gmdate('d-M-Y') . " 03:00:00 UTC] PHP Warning:  today\n");
file_put_contents(ABSPATH . 'wp-admin/error_log', "[$y 04:00:00 UTC] PHP Warning:  in the admin pages\n");
$r = $call('error_log_summary'); same([$r['all'], $r['fatal'], count($r['groups']), $r['groups'][0]['fatal'], $r['groups'][1]['n']], [4, 1, 3, true, 2], 'both logs together');

// ---------- files ----------
$empty = ["<?php\n// Silence is golden.\n", '<?php', "<?php\n/* nothing */ ?>\n", "<?php // Silence\nexit;", 'only text']; $code = ["<?php eval(\$_POST['x']);", "<?php // ?><?php system('id');", "<?php\n/* */ phpinfo();", '<?= 1 ?>'];
foreach (['is_empty_php' => [$empty, $code]] as $f => [$yes, $no]) { foreach ([[$yes, true], [$no, false]] as [$list, $is]) { foreach ($list as $text) { file_put_contents(ABSPATH . 'x.php', $text); same($call($f, ABSPATH . 'x.php'), $is, $text); } } }
$good = WP_PLUGIN_DIR . '/good'; $files = ['good.php' => '<?php // good', 'sub/a.php' => '<?php echo 1;', 'app.js' => 'x()', 'style.css' => 'a{}'];
foreach ($files as $n => $text) file_put_contents("$good/$n", $text);
$sums = ['files' => array_map(fn($t) => ['md5' => md5($t)], $files)]; $sums['files']['app.js']['md5'] = ['other', md5('x()')];
$plugins = ['good/good.php' => ['Name' => 'Good', 'Version' => '1.0'], 'gone/gone.php' => ['Name' => 'Gone Away', 'Version' => '2'], 'mine/mine.php' => ['Name' => 'My Own', 'Version' => '3'], 'twin/twin.php' => ['Name' => 'Something Else', 'Version' => '4']];
$web = ['plugin-checksums/good/1.0.json' => [200, $sums], 'slug%5D=good' => [200, ['name' => 'Good', 'last_updated' => gmdate('Y-m-d g:ia') . ' GMT']], 'slug%5D=gone' => [404, ['error' => 'closed', 'name' => 'Gone Away', 'closed' => true]],
        'slug%5D=mine' => [404, ['error' => 'Plugin not found.']], 'slug%5D=twin' => [200, ['name' => 'Twin', 'last_updated' => '2015-01-01 1:00am GMT']]];
$look = function () use ($call) { global $options; unset($options['sitewatchboard_files']); return $call('files'); };
$r = $look(); same([$r['plugins_verified'], $r['plugins_changed'], $r['plugins_closed'], $r['plugins_old'], $r['uploads_php'], $r['suspicious_files']], [1, [], ['gone'], [], 0, []], 'all well, one plugin removed from wordpress.org, one only has the same folder name');
same($r['folder_mb'] >= 0, true, 'size'); $n = count($asked); $call('files'); same(count($asked), $n, 'the second time comes from memory');
file_put_contents("$good/style.css", 'changed'); same($look()['plugins_changed'], [], 'a changed style is not a hack');
file_put_contents("$good/sub/a.php", '<?php echo 2;'); file_put_contents("$good/evil.php", '<?php eval(1);'); file_put_contents("$good/index.php", "<?php\n// Silence is golden.");
file_put_contents(ABSPATH . 'wp-content/uploads/2026/shell.PHP5', '<?php system(1);'); file_put_contents(ABSPATH . 'wp-content/uploads/index.php', '<?php // Silence');
symlink(ABSPATH, ABSPATH . 'wp-content/uploads/loop');
$r = $look(); same([$r['plugins_changed'], $r['uploads_php'], $r['suspicious_files']], [['good'], 1, ['uploads/2026/shell.PHP5', 'good/evil.php', 'good/sub/a.php']], 'a hacked website');
$web['slug%5D=good'][1]['last_updated'] = gmdate('Y-m-d', time() - 3 * 365 * 86400) . ' 1:00am GMT'; same($look()['plugins_old'], ['good'], 'abandoned');
$web = []; $r = $look(); same([$r['plugins_verified'], $r['plugins_changed'], $r['uploads_php']], [0, [], 1], 'wordpress.org does not answer');
$more = Closure::bind(function () { return self::$unfinished; }, null, 'SiteWatchBoard_Connector'); same($more(), false, 'finished');
Closure::bind(function () { self::$deadline = microtime(true) - 1; }, null, 'SiteWatchBoard_Connector')();
$r = $look(); same([$r['uploads_php'], $r['folder_mb'], $more()], [null, null, true], 'no time left: not known, ask again');
Closure::bind(function () { self::$deadline = microtime(true) + 60; }, null, 'SiteWatchBoard_Connector')(); same($call('files')['uploads_php'], 1, 'the next request does the rest');

// ---------- counting ----------
class Db { public $options = 'o', $insert_id = 5, $rows = []; function suppress_errors() { return false; } function esc_like($t) { return $t; } function prepare($q, ...$a) { return [$q, $a]; }
  function query($q) { if (strpos($q[0], 'DELETE') === 0) return 0; $this->insert_id = 9; $n = $q[1][0]; $this->rows[$n] = ($this->rows[$n] ?? 0) + 1; return $this->rows[$n] === 1 ? 1 : 2; }
  function get_var($q) { return $this->rows[$q[1][0]] ?? null; } }
$wpdb = new Db();
for ($i = 0; $i < 3; $i++) SiteWatchBoard_Connector::login_failed(); SiteWatchBoard_Connector::login_ok(); SiteWatchBoard_Connector::mail_failed();
$d = gmdate('Y-m-d'); same($wpdb->rows, ["sitewatchboard_n_login_failed_$d" => 3, "sitewatchboard_n_login_ok_$d" => 1, "sitewatchboard_n_mail_failed_$d" => 1], 'counted'); same($wpdb->insert_id, 5, 'the number of the last row stays for the caller');
same($call('counts'), null, 'counting begins now'); same($options['sitewatchboard_since'] > 0, true, 'and the start is written down'); same($call('counts'), null, 'not a whole day yet');
$options['sitewatchboard_since'] = time() - 3 * 86400; $wpdb->rows = ['sitewatchboard_n_login_failed_' . gmdate('Y-m-d', time() - 86400) => 7];
same($call('counts'), ['login_failed' => 7, 'login_ok' => 0, 'mail_failed' => 0], 'yesterday');
echo "$tests checks passed on PHP " . PHP_VERSION . "\n";
