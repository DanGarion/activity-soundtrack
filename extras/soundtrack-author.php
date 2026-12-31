<?php
/**
 * Plugin Name: Publish Activity Soundtrack posts under my name
 *
 * Optional. Lets the app keep its own WordPress user with the role Author, while its posts
 * get your name when they are published. Change the two login names below, then save this
 * file as wp-content/mu-plugins/soundtrack-author.php. Delete it to undo this.
 *
 * On a multisite network, this folder is shared by all sites. To use it on one site only,
 * remove the slashes before "if ( get_current_blog_id()" and change 2 to that site's ID. It is
 * in the address (id=...) when you edit the site under Network Admin > Sites.
 */

add_filter( 'wp_insert_post_data', function ( $data ) {
	// if ( get_current_blog_id() !== 2 ) { return $data; }

	$app = get_user_by( 'login', 'soundtrack' ); // the app's user
	$me  = get_user_by( 'login', 'your-login' ); // you

	if ( $app && $me && 'post' === $data['post_type'] && 'publish' === $data['post_status']
		&& (int) $data['post_author'] === $app->ID ) {
		$data['post_author'] = $me->ID;
	}
	return $data;
} );
