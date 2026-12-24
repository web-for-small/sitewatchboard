<?php
if ( ! defined( 'WP_UNINSTALL_PLUGIN' ) ) {
	exit;
}
foreach ( array( 'secret', 'since', 'files' ) as $swb_name ) {
	delete_option( 'sitewatchboard_' . $swb_name );
}
global $wpdb;
$wpdb->query( "DELETE FROM {$wpdb->options} WHERE option_name LIKE 'sitewatchboard\_n\_%'" ); // phpcs:ignore WordPress.DB
