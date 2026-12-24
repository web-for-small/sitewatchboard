<?php
/**
 * Plugin Name:       SiteWatchBoard Connector
 * Plugin URI:        https://github.com/web-for-small/sitewatchboard
 * Description:       Lets your own SiteWatchBoard read the health of this website: versions, waiting updates, PHP errors and changed core files. Read-only.
 * Version:           1.0.0
 * Requires at least: 6.0
 * Requires PHP:      7.4
 * Author:            WebForSmall
 * License:           GPL-2.0-or-later
 * License URI:       https://www.gnu.org/licenses/gpl-2.0.html
 *
 * Endpoint: POST /wp-json/sitewatchboard/v1/health
 * Secret:   made on activation and shown under Settings > SiteWatchBoard. To keep it out of the database, put
 *           define( 'SITEWATCHBOARD_SECRET', '<at least 32 characters>' ); in wp-config.php instead.
 * Optional: define( 'SITEWATCHBOARD_IPS', '203.0.113.5,2001:db8::5' ); only these addresses may ask.
 * Login:    headers X-SWB-Time: <unix seconds> and X-SWB-Sig: hex( HMAC-SHA256( secret, time \n POST \n /sitewatchboard/v1/health ) ).
 *           The clock may differ by 120 s, every signature works once, and wrong attempts are limited per address.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

final class SiteWatchBoard_Connector {

	const NS      = 'sitewatchboard/v1';
	const ROUTE   = '/sitewatchboard/v1/health';
	const VERSION = '1.0.0';
	const SCHEMA  = 1;
	const SKEW    = 120;      // seconds
	const MAX_BAD = 20;       // failed attempts per IP per minute before everything from that IP is refused
	const OPTION   = 'sitewatchboard_secret';
	const LOG_TAIL = 524288;  // bytes of error_log read from the end

	public static function init() {
		add_action( 'rest_api_init', array( __CLASS__, 'routes' ) );
		add_action( 'admin_menu', array( __CLASS__, 'menu' ) );
		add_filter( 'plugin_action_links_' . plugin_basename( __FILE__ ), array( __CLASS__, 'action_link' ) );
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
		echo '<p>It only allows reading health information. It cannot change anything on this website.</p>';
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
			)
		);
	}

	public static function cleanup() {
		global $wpdb;
		$wpdb->query( "DELETE FROM {$wpdb->options} WHERE option_name LIKE '\_transient\_swb\_con\_%' OR option_name LIKE '\_transient\_timeout\_swb\_con\_%'" ); // phpcs:ignore WordPress.DB
	}

	/* ---------------------------------------------------------------- auth */

	private static function deny( $code = 404 ) {
		// Same answer as a route that does not exist: gives an attacker nothing to probe.
		return new WP_Error( 'rest_no_route', 'No route was found matching the URL and request method.', array( 'status' => $code ) );
	}

	private static function client_ip() {
		return isset( $_SERVER['REMOTE_ADDR'] ) ? (string) $_SERVER['REMOTE_ADDR'] : '';
	}

	public static function authorize( WP_REST_Request $req ) {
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
		$expected = hash_hmac( 'sha256', $t . "\n" . 'POST' . "\n" . self::ROUTE, self::secret() );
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

	/* ------------------------------------------------------------- payload */

	public static function health( WP_REST_Request $req ) {
		// Never let a page cache store or serve this.
		if ( ! defined( 'DONOTCACHEPAGE' ) ) {
			define( 'DONOTCACHEPAGE', true );
		}
		do_action( 'litespeed_control_set_nocache', 'sitewatchboard' );
		nocache_headers();
		header( 'Cache-Control: no-store, max-age=0' );
		header( 'X-Robots-Tag: noindex' );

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

		// Core: minor (security, should auto-install) vs major (manual).
		$wp['core_updates']        = 0;
		$wp['core_update_type']    = null;
		$wp['core_update_version'] = null;
		$run( 'core', function () use ( &$wp, $wp_version ) {
			$c = get_site_transient( 'update_core' );
			$offers = array();
			if ( $c && ! empty( $c->updates ) ) {
				foreach ( $c->updates as $u ) {
					if ( isset( $u->response ) && 'upgrade' === $u->response && version_compare( $u->version, $wp_version, '>' ) ) {
						$offers[] = $u;
					}
				}
			}
			$wp['core_updates'] = count( $offers );
			if ( $offers ) {
				$cur   = array_slice( explode( '.', $wp_version ), 0, 2 );
				$minor = false;
				foreach ( $offers as $o ) {
					if ( array_slice( explode( '.', $o->version ), 0, 2 ) === $cur ) {
						$minor = true;
					}
				}
				$wp['core_update_type']    = $minor ? 'minor' : 'major';
				$wp['core_update_version'] = $offers[0]->version;
			}
		} );

		$pl = array();
		$th = array();
		$run( 'updates', function () use ( &$pl, &$th ) {
			$p = get_site_transient( 'update_plugins' );
			if ( $p && ! empty( $p->response ) ) {
				foreach ( array_keys( $p->response ) as $file ) {
					$pl[] = dirname( $file ) === '.' ? basename( $file, '.php' ) : dirname( $file );
				}
			}
			$t = get_site_transient( 'update_themes' );
			if ( $t && ! empty( $t->response ) ) {
				$th = array_keys( $t->response );
			}
			sort( $pl );
			sort( $th );
		} );
		$wp['plugin_updates']    = count( $pl );
		$wp['theme_updates']     = count( $th );
		$wp['plugins_to_update'] = $pl;
		$wp['themes_to_update']  = $th;

		$wp['plugins_active'] = (int) $run( 'plugins', function () {
			$n = count( (array) get_option( 'active_plugins', array() ) );
			if ( is_multisite() ) {
				$n += count( (array) get_site_option( 'active_sitewide_plugins', array() ) );
			}
			return $n;
		} );
		$wp['admins'] = (int) $run( 'admins', function () {
			$c = count_users();
			return isset( $c['avail_roles']['administrator'] ) ? (int) $c['avail_roles']['administrator'] : 0;
		} );
		$wp['db_mb'] = (float) $run( 'db_size', function () use ( $wpdb ) {
			$bytes = $wpdb->get_var( $wpdb->prepare(
				'SELECT SUM(data_length + index_length) FROM information_schema.TABLES WHERE table_schema = %s AND table_name LIKE %s',
				DB_NAME,
				$wpdb->esc_like( $wpdb->prefix ) . '%'
			) );
			return round( (float) $bytes / 1048576, 2 );
		} );
		$wp['autoload_kb'] = (int) $run( 'autoload', function () use ( $wpdb ) {
			return (int) $wpdb->get_var( "SELECT ROUND(SUM(LENGTH(option_value))/1024) FROM {$wpdb->options} WHERE autoload IN ('yes','on','auto','auto-on')" );
		} );

		// Core integrity against the official checksums (cached 6 h, md5 of ~3,500 files).
		$wp['core_modified'] = 0;
		$wp['core_missing']  = 0;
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

		$wp['cron_overdue'] = (int) $run( 'cron', function () {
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
		$wp['new_users']         = (int) $run( 'new_users', function () use ( $wpdb ) {
			$from = gmdate( 'Y-m-d 00:00:00', time() - DAY_IN_SECONDS );
			$to   = gmdate( 'Y-m-d 00:00:00' );
			return (int) $wpdb->get_var( $wpdb->prepare( "SELECT COUNT(*) FROM {$wpdb->users} WHERE user_registered >= %s AND user_registered < %s", $from, $to ) );
		} );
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

		if ( $errors ) {
			$out['errors'] = $errors;
		}
		$res = rest_ensure_response( $out );
		$res->header( 'Cache-Control', 'no-store, max-age=0' );
		return $res;
	}

	private static function error_log_summary() {
		$candidates = array( ABSPATH . 'error_log' );
		$ini        = ini_get( 'error_log' );
		if ( $ini ) {
			$candidates[] = $ini;
		}
		$file = '';
		foreach ( $candidates as $c ) {
			if ( is_string( $c ) && is_file( $c ) && is_readable( $c ) ) {
				$file = $c;
				break;
			}
		}
		$res = array( 'all' => 0, 'fatal' => 0, 'groups' => array(), 'truncated' => false );
		if ( '' === $file ) {
			return $res;
		}
		$day  = gmdate( 'd-M-Y', time() - DAY_IN_SECONDS ); // PHP logs "[11-Dec-2026 03:51:38 UTC]"
		$size = filesize( $file );
		$fh   = fopen( $file, 'r' );
		if ( ! $fh ) {
			return $res;
		}
		if ( $size > self::LOG_TAIL ) {
			fseek( $fh, -self::LOG_TAIL, SEEK_END );
			fgets( $fh ); // drop the partial first line
			$res['truncated'] = true;
		}
		$groups = array();
		$root   = rtrim( ABSPATH, '/' ) . '/';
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
