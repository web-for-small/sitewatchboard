<?php
/**
 * Plugin Name:       SiteWatchBoard Connector
 * Plugin URI:        https://github.com/web-for-small/sitewatchboard
 * Description:       Lets your own SiteWatchBoard read the health of this website: versions, waiting updates, PHP errors, logins, failed emails and changed files. Nobody can change anything through it.
 * Version:           1.2.0
 * Requires at least: 6.0
 * Requires PHP:      7.4
 * Author:            WebForSmall
 * License:           GPL-2.0-or-later
 * License URI:       https://www.gnu.org/licenses/gpl-2.0.html
 *
 * Endpoint: POST /wp-json/sitewatchboard/v1/health
 *           POST /wp-json/sitewatchboard/v1/mail-test sends one test email with fixed words, at most 10 a day. SiteWatchBoard
 *           only asks for it when the test is switched on there. The signature also covers the address it goes to.
 * Secret:   made on activation and shown under Settings > SiteWatchBoard. To keep it out of the database, put
 *           define( 'SITEWATCHBOARD_SECRET', '<at least 32 characters>' ); in wp-config.php instead.
 * Optional: define( 'SITEWATCHBOARD_IPS', '203.0.113.5,2001:db8::5' ); only these addresses may ask.
 * Login:    headers X-SWB-Time: <unix seconds> and X-SWB-Sig: hex( HMAC-SHA256( secret, time \n POST \n /sitewatchboard/v1/health ) ).
 *           The clock may differ by 120 s, every signature works once, and wrong attempts are limited per address.
 * Stores:   the secret, the number of logins and failed emails per day (for 3 days, without names or addresses), and what
 *           the last look at the files found. Everything goes away when the plugin is deleted.
 * Asks:     wordpress.org, for updates, official checksums and whether a plugin is still maintained.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

final class SiteWatchBoard_Connector {

	const NS      = 'sitewatchboard/v1';
	const ROUTE   = '/sitewatchboard/v1/health';
	const VERSION = '1.2.0';
	const MAIL_ROUTE = '/sitewatchboard/v1/mail-test';
	const MAILS   = 10;       // test emails per day
	const SCHEMA  = 1;
	const SKEW    = 120;      // seconds
	const MAX_BAD = 20;       // failed attempts per IP per minute before everything from that IP is refused
	const OPTION   = 'sitewatchboard_secret';
	const SINCE    = 'sitewatchboard_since';  // when counting began
	const COUNT    = 'sitewatchboard_n_';     // + what + _ + day (UTC)
	const FILES    = 'sitewatchboard_files';  // what the last look at the files found
	const LOG_TAIL = 524288;  // bytes of every error log read from the end
	const SECONDS  = 40;      // after this time the files have to wait; the rest follows with the next request
	const FRESH    = 21600;   // files are looked at again after 6 h
	const OLD      = 63072000; // a plugin without a new version for 2 years counts as abandoned

	private static $verdict  = null;
	private static $deadline = 0;
	private static $unfinished = false;

	public static function init() {
		add_action( 'rest_api_init', array( __CLASS__, 'routes' ) );
		add_action( 'admin_menu', array( __CLASS__, 'menu' ) );
		add_filter( 'plugin_action_links_' . plugin_basename( __FILE__ ), array( __CLASS__, 'action_link' ) );
		add_action( 'wp_login_failed', array( __CLASS__, 'login_failed' ) );
		add_action( 'wp_login', array( __CLASS__, 'login_ok' ) );
		add_action( 'wp_mail_failed', array( __CLASS__, 'mail_failed' ) );
		register_activation_hook( __FILE__, array( __CLASS__, 'activate' ) );
		register_deactivation_hook( __FILE__, array( __CLASS__, 'cleanup' ) );
	}

	/* -------------------------------------------------------------- secret */

	private static function fixed_secret() {
		return defined( 'SITEWATCHBOARD_SECRET' ) && is_string( SITEWATCHBOARD_SECRET ) ? SITEWATCHBOARD_SECRET : null;
	}

	private static function secret() {
		$s = self::fixed_secret();
		if ( null === $s ) {
			$s = (string) get_option( self::OPTION, '' );
		}
		return strlen( $s ) >= 32 ? $s : '';
	}

	private static function new_secret() {
		update_option( self::OPTION, bin2hex( random_bytes( 32 ) ), false );
	}

	public static function activate() {
		if ( null === self::fixed_secret() && '' === self::secret() ) {
			self::new_secret();
		}
		update_option( self::SINCE, time(), false );
	}

	/* ------------------------------------------------------------ counting */

	public static function login_failed() {
		self::count( 'login_failed' );
	}

	public static function login_ok() {
		self::count( 'login_ok' );
	}

	public static function mail_failed() {
		self::count( 'mail_failed' );
	}

	/** One more of today. Must never disturb the login or the email it counts. */
	private static function count( $what ) {
		global $wpdb;
		$quiet = $wpdb->suppress_errors( true );
		$id    = $wpdb->insert_id;
		$rows  = $wpdb->query( $wpdb->prepare( "INSERT INTO {$wpdb->options} (option_name, option_value, autoload) VALUES (%s, '1', 'no') ON DUPLICATE KEY UPDATE option_value = option_value + 1", self::COUNT . $what . '_' . gmdate( 'Y-m-d' ) ) );
		if ( 1 === $rows ) { // the first one today: old days can go
			self::forget( gmdate( 'Y-m-d', time() - 2 * DAY_IN_SECONDS ) );
		}
		$wpdb->insert_id = $id;
		$wpdb->suppress_errors( $quiet );
	}

	/** Remove the counters of the days before $day. */
	private static function forget( $day ) {
		global $wpdb;
		$wpdb->query( $wpdb->prepare( "DELETE FROM {$wpdb->options} WHERE option_name LIKE %s AND RIGHT(option_name, 10) < %s", $wpdb->esc_like( self::COUNT ) . '%', $day ) );
	}

	/** The numbers of yesterday (UTC), or null when counting did not run the whole day. */
	private static function counts() {
		global $wpdb;
		$since = (int) get_option( self::SINCE, 0 );
		if ( ! $since ) {
			update_option( self::SINCE, time(), false );
			return null;
		}
		$day = gmdate( 'Y-m-d', time() - DAY_IN_SECONDS );
		if ( $since > strtotime( $day . ' 00:00:00 UTC' ) ) {
			return null;
		}
		$n = array( 'login_failed' => 0, 'login_ok' => 0, 'mail_failed' => 0 );
		foreach ( array_keys( $n ) as $what ) {
			$n[ $what ] = (int) $wpdb->get_var( $wpdb->prepare( "SELECT option_value FROM {$wpdb->options} WHERE option_name = %s", self::COUNT . $what . '_' . $day ) );
		}
		return $n;
	}

	/* -------------------------------------------------------- settings page */

	public static function menu() {
		add_options_page( 'SiteWatchBoard', 'SiteWatchBoard', 'manage_options', 'sitewatchboard', array( __CLASS__, 'page' ) );
	}

	public static function action_link( $links ) {
		array_unshift( $links, '<a href="' . esc_url( admin_url( 'options-general.php?page=sitewatchboard' ) ) . '">Show secret</a>' );
		return $links;
	}

	public static function page() {
		if ( ! current_user_can( 'manage_options' ) ) {
			return;
		}
		$fixed = null !== self::fixed_secret();
		if ( ! $fixed && isset( $_POST['swb_new_secret'] ) ) {
			check_admin_referer( 'swb_new_secret' );
			self::new_secret();
			echo '<div class="notice notice-success"><p>New secret made. Paste it into SiteWatchBoard now: the old one no longer works.</p></div>';
		}
		echo '<div class="wrap"><h1>SiteWatchBoard</h1>';
		if ( $fixed ) {
			echo '<p>' . ( self::secret() ? 'The secret is set in wp-config.php (SITEWATCHBOARD_SECRET).' : 'SITEWATCHBOARD_SECRET in wp-config.php is too short. It needs at least 32 characters.' ) . '</p></div>';
			return;
		}
		echo '<p>Copy this secret into SiteWatchBoard: Edit website &gt; WordPress details &gt; With our plugin.</p>';
		echo '<p><input type="text" class="large-text code" readonly onfocus="this.select()" value="' . esc_attr( self::secret() ) . '"></p>';
		echo '<p>It only allows reading health information and sending a test email with fixed words. Nobody can change anything on this website with it. The plugin counts logins and emails that could not be sent, as plain numbers without names or addresses.</p>';
		echo '<form method="post">';
		wp_nonce_field( 'swb_new_secret' );
		echo '<p><button class="button" name="swb_new_secret" value="1">Make a new secret</button></p></form></div>';
	}

	public static function routes() {
		// No secret (or a weak one) = endpoint does not exist.
		if ( '' === self::secret() ) {
			return;
		}
		register_rest_route(
			self::NS,
			'/health',
			array(
				'methods'             => 'POST',
				'callback'            => array( __CLASS__, 'health' ),
				'permission_callback' => array( __CLASS__, 'authorize' ),
				'show_in_index'       => false,
			)
		);
		register_rest_route(
			self::NS,
			'/mail-test',
			array(
				'methods'             => 'POST',
				'callback'            => array( __CLASS__, 'mail_test' ),
				'permission_callback' => array( __CLASS__, 'authorize_mail' ),
				'show_in_index'       => false,
			)
		);
	}

	public static function cleanup() {
		global $wpdb;
		self::forget( '9999' );
		delete_option( self::SINCE );
		delete_option( self::FILES );
		$wpdb->query( "DELETE FROM {$wpdb->options} WHERE option_name LIKE '\_transient\_swb\_con\_%' OR option_name LIKE '\_transient\_timeout\_swb\_con\_%'" ); // phpcs:ignore WordPress.DB
	}

	/* ---------------------------------------------------------------- auth */

	private static function deny( $code = 404 ) {
		// Same answer as a route that does not exist: it does not say what was wrong.
		return new WP_Error( 'rest_no_route', 'No route was found matching the URL and request method.', array( 'status' => $code ) );
	}

	private static function client_ip() {
		return isset( $_SERVER['REMOTE_ADDR'] ) ? (string) $_SERVER['REMOTE_ADDR'] : '';
	}

	/** WordPress asks twice per request (the second time for the Allow header), but a signature works only once. */
	public static function authorize( WP_REST_Request $req ) {
		if ( null === self::$verdict || self::$verdict[0] !== $req ) {
			self::$verdict = array( $req, self::check( $req, self::ROUTE ) );
		}
		return self::$verdict[1];
	}

	public static function authorize_mail( WP_REST_Request $req ) {
		if ( null === self::$verdict || self::$verdict[0] !== $req ) {
			self::$verdict = array( $req, self::check( $req, self::MAIL_ROUTE . "\n" . $req->get_body() ) );
		}
		return self::$verdict[1];
	}

	/** $what: the route, and everything else the signature has to cover. */
	private static function check( WP_REST_Request $req, $what ) {
		$ip      = self::client_ip();
		$bad_key = 'swb_con_bad_' . md5( $ip . floor( time() / 60 ) );
		$bad     = (int) get_transient( $bad_key );
		if ( $bad >= self::MAX_BAD ) {
			return self::deny( 429 );
		}
		$fail = function () use ( $bad_key, $bad ) {
			set_transient( $bad_key, $bad + 1, 120 );
			return self::deny();
		};

		if ( defined( 'SITEWATCHBOARD_IPS' ) && SITEWATCHBOARD_IPS ) {
			$allowed = array_map( 'trim', explode( ',', (string) SITEWATCHBOARD_IPS ) );
			if ( ! in_array( $ip, $allowed, true ) ) {
				return $fail();
			}
		}

		$t   = (string) $req->get_header( 'x_swb_time' );
		$sig = strtolower( (string) $req->get_header( 'x_swb_sig' ) );
		if ( ! ctype_digit( $t ) || strlen( $t ) > 12 || ! preg_match( '/^[0-9a-f]{64}$/', $sig ) ) {
			return $fail();
		}
		if ( abs( time() - (int) $t ) > self::SKEW ) {
			return $fail();
		}
		$expected = hash_hmac( 'sha256', $t . "\n" . 'POST' . "\n" . $what, self::secret() );
		if ( ! hash_equals( $expected, $sig ) ) {
			return $fail();
		}
		// One use per signature (replay protection inside the skew window).
		$nonce = 'swb_con_n_' . substr( $sig, 0, 32 );
		if ( get_transient( $nonce ) ) {
			return $fail();
		}
		set_transient( $nonce, 1, self::SKEW * 2 );
		return true;
	}

	/** Never let a page cache store or serve an answer. */
	private static function no_cache() {
		if ( ! defined( 'DONOTCACHEPAGE' ) ) {
			define( 'DONOTCACHEPAGE', true );
		}
		do_action( 'litespeed_control_set_nocache', 'sitewatchboard' );
		nocache_headers();
		header( 'Cache-Control: no-store, max-age=0' );
		header( 'X-Robots-Tag: noindex' );
	}

	/* ---------------------------------------------------------- test email */

	/** Sends one email the way the forms of this website do, with fixed words and a code. SiteWatchBoard looks for the code in its mailbox. */
	public static function mail_test( WP_REST_Request $req ) {
		self::no_cache();
		$d    = json_decode( $req->get_body(), true );
		$to   = is_array( $d ) && isset( $d['to'] ) && is_string( $d['to'] ) ? $d['to'] : '';
		$code = is_array( $d ) && isset( $d['code'] ) && is_string( $d['code'] ) ? $d['code'] : '';
		if ( ! is_email( $to ) || ! preg_match( '/^[0-9a-f]{16}$/D', $code ) ) {
			return new WP_Error( 'swb_wrong', 'Wrong address or code.', array( 'status' => 400 ) );
		}
		$key  = 'swb_con_mails_' . gmdate( 'Ymd' );
		$sent = (int) get_transient( $key );
		if ( $sent >= self::MAILS ) {
			return self::deny( 429 );
		}
		set_transient( $key, $sent + 1, DAY_IN_SECONDS );
		$why    = '';
		$listen = function ( $e ) use ( &$why ) {
			$why = $e->get_error_message();
		};
		remove_action( 'wp_mail_failed', array( __CLASS__, 'mail_failed' ) ); // it is not an email of a visitor
		add_action( 'wp_mail_failed', $listen );
		try {
			$ok = (bool) wp_mail( $to, 'SiteWatchBoard test ' . $code, "This email shows that the forms of this website can send emails:\n" . home_url( '/' ) . "\n\nYou can delete it." );
		} catch ( \Throwable $e ) {
			$ok  = false;
			$why = $e->getMessage();
		}
		remove_action( 'wp_mail_failed', $listen );
		add_action( 'wp_mail_failed', array( __CLASS__, 'mail_failed' ) );
		return rest_ensure_response( array( 'sent' => $ok, 'error' => $ok ? '' : substr( (string) $why, 0, 200 ) ) );
	}

	/* ------------------------------------------------------------- payload */

	public static function health( WP_REST_Request $req ) {
		self::no_cache();

		if ( function_exists( 'set_time_limit' ) ) {
			@set_time_limit( 120 ); // phpcs:ignore WordPress.PHP
		}
		$most           = (int) ini_get( 'max_execution_time' );
		self::$deadline = microtime( true ) + ( $most > 0 ? min( self::SECONDS, $most * 0.7 ) : self::SECONDS );

		// A part that fails gives null: "not known" is not the same as "none".
		$errors = array();
		$out    = array(
			'schema'    => self::SCHEMA,
			'plugin'    => self::VERSION,
			'generated' => time(),
			'wp'        => array(),
		);
		$run = function ( $label, $fn ) use ( &$errors ) {
			try {
				return $fn();
			} catch ( \Throwable $e ) {
				$errors[] = $label . ': ' . substr( $e->getMessage(), 0, 120 );
				return null;
			}
		};

		global $wp_version, $wpdb;
		require_once ABSPATH . 'wp-admin/includes/update.php';
		require_once ABSPATH . 'wp-admin/includes/plugin.php';

		$wp = array(
			'version' => $wp_version,
			'php'     => PHP_VERSION,
		);

		// Fresh update data from wordpress.org, at most every 6 h (the same data WP-Admin shows).
		$run( 'refresh', function () {
			$stale = time() - 6 * HOUR_IN_SECONDS;
			$c = get_site_transient( 'update_core' );
			if ( ! $c || empty( $c->last_checked ) || $c->last_checked < $stale ) {
				wp_version_check( array(), true );
			}
			$p = get_site_transient( 'update_plugins' );
			if ( ! $p || empty( $p->last_checked ) || $p->last_checked < $stale ) {
				wp_update_plugins();
			}
			$t = get_site_transient( 'update_themes' );
			if ( ! $t || empty( $t->last_checked ) || $t->last_checked < $stale ) {
				wp_update_themes();
			}
		} );

		$core = $run( 'core', function () use ( $wp_version ) {
			$c = get_site_transient( 'update_core' );
			return $c && isset( $c->updates ) ? self::core_update( $c->updates, $wp_version ) : null;
		} );
		$wp  += is_array( $core ) ? $core : array();

		foreach ( array( 'plugin', 'theme' ) as $kind ) {
			$names = $run( $kind . '_updates', function () use ( $kind ) {
				$u = get_site_transient( 'update_' . $kind . 's' );
				if ( ! $u || ! isset( $u->last_checked ) ) {
					return null;
				}
				$found = array();
				foreach ( array_keys( empty( $u->response ) ? array() : (array) $u->response ) as $file ) {
					$found[] = 'theme' === $kind ? (string) $file : self::slug( $file );
				}
				sort( $found );
				return $found;
			} );
			$wp[ $kind . '_updates' ]       = is_array( $names ) ? count( $names ) : null;
			$wp[ $kind . 's_to_update' ] = $names;
		}

		$wp['plugins_active'] = $run( 'plugins', function () {
			$n = count( (array) get_option( 'active_plugins', array() ) );
			if ( is_multisite() ) {
				$n += count( (array) get_site_option( 'active_sitewide_plugins', array() ) );
			}
			return $n;
		} );
		$wp['admins'] = $run( 'admins', function () {
			$c = count_users();
			return isset( $c['avail_roles']['administrator'] ) ? (int) $c['avail_roles']['administrator'] : 0;
		} );
		$wp['db_mb'] = $run( 'db_size', function () use ( $wpdb ) {
			$bytes = $wpdb->get_var( $wpdb->prepare(
				'SELECT SUM(data_length + index_length) FROM information_schema.TABLES WHERE table_schema = %s AND table_name LIKE %s',
				DB_NAME,
				$wpdb->esc_like( $wpdb->prefix ) . '%'
			) );
			return null === $bytes ? null : round( (float) $bytes / 1048576, 2 );
		} );
		$wp['autoload_kb'] = $run( 'autoload', function () use ( $wpdb ) {
			$kb = $wpdb->get_var( "SELECT ROUND(SUM(LENGTH(option_value))/1024) FROM {$wpdb->options} WHERE autoload IN ('yes','on','auto','auto-on')" );
			return null === $kb ? null : (int) $kb;
		} );

		// Core integrity against the official checksums (cached 6 h, md5 of ~3,500 files).
		$integrity = $run( 'integrity', function () use ( $wp_version ) {
			$cached = get_transient( 'swb_con_integrity_' . $wp_version );
			if ( is_array( $cached ) ) {
				return $cached;
			}
			$sums = get_core_checksums( $wp_version, get_locale() );
			$us   = ( 'en_US' === get_locale() ) ? $sums : get_core_checksums( $wp_version, 'en_US' );
			if ( empty( $sums ) || ! is_array( $sums ) ) {
				$sums = $us;
			}
			if ( empty( $sums ) || ! is_array( $sums ) ) {
				return null;
			}
			// Localised installs: a file is fine if it matches the locale package OR the en_US one (e.g. wp-includes/version.php).
			$us = is_array( $us ) ? $us : array();
			$harmless = array( 'readme.html', 'license.txt', 'wp-config-sample.php' ); // removed on purpose when hardening
			$mod = 0;
			$mis = 0;
			foreach ( $sums as $file => $md5 ) {
				if ( 0 === strpos( $file, 'wp-content/' ) ) {
					continue;
				}
				$path = ABSPATH . $file;
				if ( ! is_file( $path ) ) {
					if ( ! in_array( $file, $harmless, true ) ) {
						$mis++;
					}
				} elseif ( md5_file( $path ) !== $md5 && ( ! isset( $us[ $file ] ) || md5_file( $path ) !== $us[ $file ] ) ) {
					$mod++;
				}
			}
			$r = array( 'modified' => $mod, 'missing' => $mis );
			set_transient( 'swb_con_integrity_' . $wp_version, $r, 6 * HOUR_IN_SECONDS );
			return $r;
		} );
		if ( is_array( $integrity ) ) {
			$wp['core_modified']      = $integrity['modified'];
			$wp['core_missing']       = $integrity['missing'];
			$wp['core_checksums_ok']  = ( 0 === $integrity['modified'] + $integrity['missing'] );
		} else {
			$wp['core_checksums_ok'] = null; // could not be checked (no checksums for this version)
		}

		$wp['cron_overdue'] = $run( 'cron', function () {
			$over = 0;
			$now  = time();
			foreach ( (array) _get_cron_array() as $ts => $hooks ) {
				if ( is_numeric( $ts ) && $ts < $now - 3600 ) {
					foreach ( (array) $hooks as $events ) {
						$over += count( (array) $events );
					}
				}
			}
			return $over;
		} );
		$wp['registration_open'] = '1' === (string) get_option( 'users_can_register' );
		$wp['new_users']         = $run( 'new_users', function () use ( $wpdb ) {
			$from = gmdate( 'Y-m-d 00:00:00', time() - DAY_IN_SECONDS );
			$to   = gmdate( 'Y-m-d 00:00:00' );
			$n    = $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM {$wpdb->users} WHERE user_registered >= %s AND user_registered < %s", $from, $to ) );
			return null === $n ? null : (int) $n;
		} );

		$counts = $run( 'counts', function () {
			return self::counts();
		} );
		if ( is_array( $counts ) ) {
			$wp['logins_failed'] = $counts['login_failed'];
			$wp['logins_ok']     = $counts['login_ok'];
			$wp['mails_failed']  = $counts['mail_failed'];
		}
		$wp['search_hidden'] = '0' === (string) get_option( 'blog_public' );
		$wp['errors_shown']  = $run( 'errors_shown', function () {
			return WP_DEBUG && null !== WP_DEBUG_DISPLAY ? (bool) WP_DEBUG_DISPLAY : self::on( ini_get( 'display_errors' ) );
		} );
		$files = $run( 'files', function () {
			return self::files();
		} );
		$wp   += is_array( $files ) ? $files : array();
		$out['wp'] = $wp;

		// PHP errors written yesterday (UTC): count + grouped messages, newest data only (last 512 KB of the log).
		$errs = $run( 'php_errors', function () {
			return self::error_log_summary();
		} );
		if ( is_array( $errs ) ) {
			$out['php_errors'] = $errs['all'];
			$out['php_fatals'] = $errs['fatal'];
			if ( $errs['groups'] ) {
				$out['php_error_groups'] = $errs['groups'];
			}
			if ( $errs['truncated'] ) {
				$out['php_errors_truncated'] = true;
			}
		}

		if ( self::$unfinished ) {
			$out['unfinished'] = true;
		}
		if ( $errors ) {
			$out['errors'] = $errors;
		}
		$res = rest_ensure_response( $out );
		$res->header( 'Cache-Control', 'no-store, max-age=0' );
		return $res;
	}

	private static function on( $value ) {
		return in_array( strtolower( trim( (string) $value ) ), array( '1', 'on', 'yes', 'true', 'stdout' ), true );
	}

	private static function slug( $file ) {
		return '.' === dirname( $file ) ? basename( $file, '.php' ) : dirname( $file );
	}

	/** The waiting WordPress versions. A security release for the own branch is only offered as "autoupdate". */
	private static function core_update( $offers, $version ) {
		$branch = function ( $v ) {
			return array_slice( explode( '.', preg_replace( '/[^0-9.].*$/', '', $v ) ), 0, 2 );
		};
		$best   = array( 'minor' => null, 'major' => null );
		foreach ( (array) $offers as $o ) {
			if ( ! isset( $o->response, $o->version ) || ! in_array( $o->response, array( 'upgrade', 'autoupdate' ), true ) || ! version_compare( $o->version, $version, '>' ) ) {
				continue;
			}
			$type = $branch( $o->version ) === $branch( $version ) ? 'minor' : 'major';
			if ( null === $best[ $type ] || version_compare( $o->version, $best[ $type ], '>' ) ) {
				$best[ $type ] = $o->version;
			}
		}
		$best = array_filter( $best );
		return array(
			'core_updates'        => count( $best ),
			'core_update_type'    => $best ? key( $best ) : null, // the security release comes first
			'core_update_version' => $best ? reset( $best ) : null,
		);
	}

	/* --------------------------------------------------------------- files */

	/** Is there time for more? If not, SiteWatchBoard is told to ask again for the rest. */
	private static function time_for( $seconds ) {
		if ( self::$deadline - microtime( true ) > $seconds ) {
			return true;
		}
		self::$unfinished = true;
		return false;
	}

	/** All files below $dir, without following links. */
	private static function walk( $dir, $skip = '' ) {
		$todo = array( rtrim( $dir, '/' ) );
		while ( $todo ) {
			$d = array_pop( $todo );
			$h = @opendir( $d ); // phpcs:ignore WordPress.PHP
			if ( ! $h ) {
				continue;
			}
			while ( false !== ( $name = readdir( $h ) ) ) {
				$path = $d . '/' . $name;
				if ( '.' === $name || '..' === $name || $path === $skip || is_link( $path ) ) {
					continue;
				}
				if ( is_dir( $path ) ) {
					$todo[] = $path;
				} else {
					yield $path;
				}
			}
			closedir( $h );
		}
	}

	private static function is_php( $name ) {
		return (bool) preg_match( '/\.(php\d?|phtml|phar|pht|phps)$/i', $name );
	}

	/** A PHP file without any code, like the "Silence is golden" index.php of many plugins. */
	private static function is_empty_php( $path ) {
		if ( (int) @filesize( $path ) > 500 ) { // phpcs:ignore WordPress.PHP
			return false;
		}
		$text = @file_get_contents( $path ); // phpcs:ignore WordPress.PHP, WordPress.WP
		return is_string( $text ) && ( false === strpos( $text, '<?' ) || preg_match( '#^\s*<\?php\s*((//|\#)[^\n?<]*(\n|$)|/\*[^?<]*?\*/|\s|exit;|die;)*(\?>)?\s*$#', $text ) );
	}

	/** Changed plugin files, plugins nobody looks after, PHP files between the uploads, and the size of the folder. */
	private static function files() {
		$old   = get_option( self::FILES );
		$old   = is_array( $old ) ? $old : array();
		$state = array(
			'plugins' => self::plugins( isset( $old['plugins'] ) && is_array( $old['plugins'] ) ? $old['plugins'] : array() ),
			'folder'  => isset( $old['folder']['t'] ) && $old['folder']['t'] > time() - self::FRESH ? $old['folder'] : self::folder(),
		);
		update_option( self::FILES, $state, false );

		$out = array( 'plugins_verified' => 0, 'plugins_changed' => array(), 'plugins_closed' => array(), 'plugins_old' => array(), 'suspicious_files' => array() );
		foreach ( $state['plugins'] as $slug => $p ) {
			if ( is_array( $p['changed'] ) ) {
				$out['plugins_verified']++;
				if ( $p['changed'] ) {
					$out['plugins_changed'][] = (string) $slug;
					foreach ( $p['changed'] as $f ) {
						$out['suspicious_files'][] = $slug . '/' . $f;
					}
				}
			}
			if ( 'closed' === $p['care'] || 'old' === $p['care'] ) {
				$out[ 'plugins_' . $p['care'] ][] = (string) $slug;
			}
		}
		$out['uploads_php']      = $state['folder']['php'];
		$out['folder_mb']        = $state['folder']['mb'];
		$out['suspicious_files'] = array_slice( array_merge( $state['folder']['list'], $out['suspicious_files'] ), 0, 10 );
		return $out;
	}

	/** $known: what is known from last time, slug => array. Plugins that were not looked at for the longest time come first. */
	private static function plugins( $known ) {
		$offers = get_site_transient( 'update_plugins' );
		$list   = array();
		foreach ( get_plugins() as $file => $head ) {
			$slug = self::slug( $file );
			if ( isset( $list[ $slug ] ) && basename( $file, '.php' ) !== $slug ) {
				continue; // a second plugin in the same folder
			}
			$p = isset( $known[ $slug ]['version'] ) && $known[ $slug ]['version'] === $head['Version'] ? $known[ $slug ] : array();
			$p += array( 'version' => $head['Version'], 'asked' => 0, 'care' => '', 'looked' => 0, 'changed' => null );
			// wordpress.org knows best which plugins are its own
			$official = null;
			foreach ( array( 'response', 'no_update' ) as $part ) {
				$o = isset( $offers->$part[ $file ] ) ? (object) $offers->$part[ $file ] : null;
				if ( $o && isset( $o->id, $o->slug ) && 0 === strpos( $o->id, 'w.org/plugins/' ) ) {
					$official = $o->slug;
				}
			}
			$list[ $slug ] = array( $p, $official, $head['Name'], '.' === dirname( $file ) ? '' : WP_PLUGIN_DIR . '/' . $slug );
		}
		uasort( $list, function ( $a, $b ) {
			return ( $a[0]['looked'] <=> $b[0]['looked'] ) ?: ( $a[0]['asked'] <=> $b[0]['asked'] );
		} );
		$out = array();
		foreach ( $list as $slug => $entry ) {
			list( $p, $official, $name, $dir ) = $entry;
			if ( $p['asked'] < time() - DAY_IN_SECONDS + 7200 && self::time_for( 5 ) ) {
				$care = self::care( $official ? $official : $slug, $official ? '' : $name );
				if ( null !== $care ) {
					$p['care']  = $care;
					$p['asked'] = time();
				}
			}
			if ( $official && $dir && $p['looked'] < time() - self::FRESH && self::time_for( 5 ) ) {
				$changed = self::changed( $dir, $official, $p['version'] );
				if ( false !== $changed ) {
					$p['changed'] = $changed;
					$p['looked']  = time();
				}
			}
			$out[ $slug ] = $p;
		}
		ksort( $out );
		return $out;
	}

	private static function ask( $url ) {
		$r = wp_remote_get( $url, array( 'timeout' => 10 ) );
		return is_wp_error( $r ) ? array( 0, null ) : array( (int) wp_remote_retrieve_response_code( $r ), json_decode( wp_remote_retrieve_body( $r ), true ) );
	}

	/** Does somebody look after this plugin? "closed", "old", "" (yes, or it is not from wordpress.org) or null (no answer).
	 *  $name: set when it is not sure that the plugin is from wordpress.org. Then the name must fit too. */
	private static function care( $slug, $name ) {
		list( , $d ) = self::ask( 'https://api.wordpress.org/plugins/info/1.2/?action=plugin_information&request%5Bslug%5D=' . rawurlencode( $slug ) . '&request%5Bfields%5D%5Bsections%5D=0&request%5Bfields%5D%5Bversions%5D=0' );
		if ( ! is_array( $d ) ) {
			return null;
		}
		if ( '' !== $name ) {
			$short = function ( $s ) {
				return preg_replace( '/[^a-z0-9]/', '', strtolower( html_entity_decode( (string) $s ) ) );
			};
			$a = $short( $name );
			$b = $short( isset( $d['name'] ) ? $d['name'] : '' );
			if ( '' === $a || '' === $b || ( false === strpos( $a, $b ) && false === strpos( $b, $a ) ) ) {
				return '';
			}
		}
		if ( ! empty( $d['closed'] ) || ( isset( $d['error'] ) && 'closed' === $d['error'] ) ) {
			return 'closed';
		}
		$last = isset( $d['last_updated'] ) ? strtotime( (string) $d['last_updated'] ) : false;
		return $last && $last < time() - self::OLD ? 'old' : '';
	}

	/** Program files of a plugin that differ from the official ones, or PHP files that do not belong to it.
	 *  null: there is no official list. false: no answer now. */
	private static function changed( $dir, $slug, $version ) {
		list( $code, $d ) = self::ask( 'https://downloads.wordpress.org/plugin-checksums/' . rawurlencode( $slug ) . '/' . rawurlencode( $version ) . '.json' );
		if ( 404 === $code ) {
			return null;
		}
		if ( 200 !== $code || empty( $d['files'] ) || ! is_array( $d['files'] ) ) {
			return false;
		}
		$found = array();
		foreach ( self::walk( $dir ) as $path ) {
			if ( ! self::time_for( 0 ) ) {
				return false;
			}
			$name = substr( $path, strlen( $dir ) + 1 );
			$php  = self::is_php( $name );
			if ( isset( $d['files'][ $name ]['md5'] ) ) {
				if ( ( $php || preg_match( '/\.(js|mjs|inc)$/i', $name ) ) && ! in_array( @md5_file( $path ), (array) $d['files'][ $name ]['md5'], true ) ) { // phpcs:ignore WordPress.PHP
					$found[] = $name;
				}
			} elseif ( $php && ! self::is_empty_php( $path ) ) {
				$found[] = $name;
			}
		}
		sort( $found );
		return array_slice( $found, 0, 20 );
	}

	/** Size of the website folder and PHP files between the uploads. null: there was not enough time. */
	private static function folder() {
		$up    = wp_upload_dir( null, false );
		$up    = isset( $up['basedir'] ) ? rtrim( $up['basedir'], '/' ) : '';
		$out   = array( 't' => time(), 'mb' => null, 'php' => null, 'list' => array() );
		$bytes = 0;
		$php   = 0;
		foreach ( array( $up, rtrim( ABSPATH, '/' ) ) as $i => $dir ) {
			if ( '' === $dir ) {
				continue;
			}
			foreach ( self::walk( $dir, $i ? $up : '' ) as $n => $path ) {
				if ( 0 === $n % 200 && ! self::time_for( 0 ) ) {
					$out['t']   = 0;
					$out['php'] = 0 === $i ? ( $php ? $php : null ) : $php;
					return $out;
				}
				$bytes += (int) @filesize( $path ); // phpcs:ignore WordPress.PHP
				if ( 0 === $i && self::is_php( $path ) && ! self::is_empty_php( $path ) ) {
					$php++;
					if ( $php <= 10 ) {
						$out['list'][] = 'uploads' . substr( $path, strlen( $dir ) );
					}
				}
			}
		}
		$out['mb']  = round( $bytes / 1048576, 1 );
		$out['php'] = $php;
		return $out;
	}

	/* ---------------------------------------------------------- PHP errors */

	/** The error logs of this website, or null when nobody can know: PHP writes none, or not to a file we can read. */
	private static function error_logs() {
		$ini = (string) ini_get( 'error_log' );
		$own = '' !== $ini && 'syslog' !== $ini;
		$abs = $own && ( '/' === $ini[0] || preg_match( '#^[A-Za-z]:[\\\\/]#', $ini ) );
		$try = array( ABSPATH . 'error_log' );
		if ( $abs ) {
			$try[] = $ini;
		} elseif ( $own ) { // a bare name: PHP writes it into the folder of the page that was called
			$try[] = ABSPATH . $ini;
			$try[] = ABSPATH . 'wp-admin/' . $ini;
		}
		$found = array();
		foreach ( $try as $f ) {
			if ( @is_file( $f ) && @is_readable( $f ) ) { // phpcs:ignore WordPress.PHP
				$found[ (string) realpath( $f ) ] = $f;
			}
		}
		if ( $found ) {
			return array_values( $found );
		}
		// PHP makes the file with the first error, so no file is good news if it could be made
		$could = self::on( ini_get( 'log_errors' ) ) && $own && ( $abs ? ! @file_exists( $ini ) && @is_writable( dirname( $ini ) ) : @is_writable( ABSPATH ) ); // phpcs:ignore WordPress.PHP
		return $could ? array() : null;
	}

	private static function error_log_summary() {
		$files = self::error_logs();
		if ( null === $files ) {
			return null;
		}
		$res    = array( 'all' => 0, 'fatal' => 0, 'groups' => array(), 'truncated' => false );
		$groups = array();
		$root   = rtrim( ABSPATH, '/' ) . '/';
		$day  = gmdate( 'd-M-Y', time() - DAY_IN_SECONDS ); // PHP logs "[11-Dec-2026 03:51:38 UTC]"
		foreach ( $files as $file ) {
			$size = filesize( $file );
			$fh   = fopen( $file, 'r' );
			if ( ! $fh ) {
				continue;
			}
			if ( $size > self::LOG_TAIL ) {
				fseek( $fh, -self::LOG_TAIL, SEEK_END );
				fgets( $fh ); // drop the partial first line
				$res['truncated'] = true;
			}
			while ( false !== ( $l = fgets( $fh ) ) ) {
				if ( 0 !== strpos( $l, '[' . $day ) ) {
					continue;
				}
				$res['all']++;
				$isf = false !== stripos( $l, 'Fatal' );
				if ( $isf ) {
					$res['fatal']++;
				}
				$t   = substr( $l, 13, 8 );
				$msg = trim( preg_replace( '/^\[[^\]]+\]\s*/', '', $l ) );
				$msg = str_replace( $root, '', $msg );
				$key = preg_replace( '/\b\d+\b/', 'N', $msg );
				if ( ! isset( $groups[ $key ] ) ) {
					$groups[ $key ] = array( 'msg' => function_exists( 'mb_substr' ) ? mb_substr( $key, 0, 220 ) : substr( $key, 0, 220 ), 'n' => 0, 'first' => $t, 'last' => $t, 'fatal' => $isf, 'times' => array() );
				}
				$groups[ $key ]['n']++;
				$groups[ $key ]['last'] = $t;
				if ( ! in_array( $t, $groups[ $key ]['times'], true ) ) {
					$groups[ $key ]['times'][] = $t;
				}
			}
			fclose( $fh );
		}
		usort( $groups, function ( $a, $b ) {
			return ( (int) $b['fatal'] <=> (int) $a['fatal'] ) ?: ( $b['n'] <=> $a['n'] );
		} );
		$groups = array_slice( $groups, 0, 8 );
		foreach ( $groups as &$g ) {
			$g['events']   = count( $g['times'] );
			$g['times']    = array_slice( $g['times'], 0, 6 );
			$g['requests'] = array();
		}
		unset( $g );
		$res['groups'] = $groups;
		return $res;
	}
}

SiteWatchBoard_Connector::init();
