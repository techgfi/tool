<?php
/**
 * Plugin Name: GFI publication reviews
 * Description: Applies guarded Supabase corrections to existing WP Job Manager listings.
 */
defined( 'ABSPATH' ) || exit;

add_action( 'init', function () {
    if ( ! wp_next_scheduled( 'gfi_publication_review_tick' ) ) {
        wp_schedule_event( time() + 60, 'hourly', 'gfi_publication_review_tick' );
    }
} );

function gfi_review_matches( $id, $event ) {
    return get_post_type( $id ) === 'job_listing'
        && (string) get_post_meta( $id, '_supabase_id', true ) === (string) $event['publication_id']
        && (string) get_post_meta( $id, '_supabase_source_table', true ) === $event['source_table']
        && (string) get_post_meta( $id, '_supabase_job_id', true ) === (string) $event['job_id']
        && get_post_meta( $id, '_application', true ) === $event['job_url'];
}

function gfi_apply_review( $id, $event ) {
    if ( ! gfi_review_matches( $id, $event ) ) {
        return false;
    }
    $status = get_post_status( $id );
    if ( 'expired' === $status || 'trash' === $status ) {
        return true;
    }
    if ( 'publish' !== $status ) {
        return false;
    }
    if ( in_array( $event['action'], [ 'closed', 'duplicate', 'irrelevant' ], true ) ) {
        if ( ! get_post_status_object( 'expired' ) ) {
            return false;
        }
        $old_date = $event['before_values']['expiry_date'] ?? null;
        if ( ! $old_date || get_post_meta( $id, '_job_expires', true ) !== $old_date ) {
            return false; // A renewal or manual edit takes precedence.
        }
        $result = wp_update_post( [ 'ID' => $id, 'post_status' => 'expired' ], true );
        return ! is_wp_error( $result ) && $result && 'expired' === get_post_status( $id );
    }
    if ( 'repair' !== $event['action'] || empty( $event['changes'] ) ) {
        return false;
    }
    $fields = [ 'min_ex' => '_min_experience', 'max_ex' => '_max_experience', 'experience_range' => '_experience_range' ];
    foreach ( $event['changes'] as $key => $value ) {
        $old = (string) ( $event['before_values'][ $key ] ?? '' );
        if ( isset( $fields[ $key ] ) ) {
            $current = (string) get_post_meta( $id, $fields[ $key ], true );
            if ( $current === (string) $value ) {
                continue;
            }
            if ( $current !== $old || ! update_post_meta( $id, $fields[ $key ], (string) $value ) ) {
                return false;
            }
        } elseif ( 'generated_description' === $key ) {
            $current = get_post_field( 'post_content', $id, 'raw' );
            $clean = wp_kses_post( $value );
            if ( $current === $clean ) {
                continue;
            }
            if ( $current !== wp_kses_post( $old ) ) {
                return false;
            }
            $result = wp_update_post( [ 'ID' => $id, 'post_content' => wp_slash( $clean ) ], true );
            if ( ! $result || is_wp_error( $result ) ) {
                return false;
            }
        } elseif ( 'department' === $key ) {
            $terms = wp_get_object_terms( $id, 'job_listing_category', [ 'fields' => 'names' ] );
            if ( is_wp_error( $terms ) || count( $terms ) !== 1 ) {
                return false;
            }
            $current = html_entity_decode( $terms[0], ENT_QUOTES, 'UTF-8' );
            if ( $current === $value ) {
                continue;
            }
            if ( $current !== $old || is_wp_error( wp_set_object_terms( $id, sanitize_text_field( $value ), 'job_listing_category' ) ) ) {
                return false;
            }
        } else {
            return false;
        }
    }
    return true;
}

add_action( 'gfi_publication_review_tick', function () {
    if ( ! defined( 'SB_SERVICE_KEY' ) || ! SB_SERVICE_KEY || ! defined( 'SB_PROJECT_URL' ) || ! function_exists( 'sb_sync_headers' ) ) {
        return;
    }
    $url = SB_PROJECT_URL . '/rest/v1/publication_reviews';
    $options = [ 'headers' => sb_sync_headers(), 'timeout' => 15, 'redirection' => 0 ];
    $cursor = absint( get_option( 'gfi_review_cursor', 0 ) );
    $response = wp_remote_get( $url . '?action=neq.suspect&delivered_at=is.null&order=publication_id.asc&limit=25&publication_id=gt.' . $cursor, $options );
    if ( is_wp_error( $response ) || 200 !== wp_remote_retrieve_response_code( $response ) ) {
        return;
    }
    $events = json_decode( wp_remote_retrieve_body( $response ), true );
    if ( ! is_array( $events ) ) {
        return;
    }
    $now = time();
    $retry_after = get_option( 'gfi_review_retry_after', [] );
    if ( ! is_array( $retry_after ) ) {
        $retry_after = [];
    }
    $retry_after = array_filter( $retry_after, function ( $ts ) use ( $now ) {
        return intval( $ts ) > $now;
    } );
    $retry_dirty = false;
    foreach ( $events as $event ) {
        $pub_id = (string) intval( $event['publication_id'] );
        if ( isset( $retry_after[ $pub_id ] ) ) {
            continue;
        }
        $ids = get_posts( [
            'post_type' => 'job_listing', 'post_status' => [ 'publish', 'expired', 'trash' ],
            'meta_key' => '_supabase_id', 'meta_value' => $event['publication_id'],
            'fields' => 'ids', 'numberposts' => 2,
        ] );
        if ( count( $ids ) !== 1 || ! gfi_apply_review( $ids[0], $event ) ) {
            $retry_after[ $pub_id ] = $now + 6 * 3600;
            $retry_dirty = true;
            error_log( '[GFI] Review requires inspection for publication ' . intval( $event['publication_id'] ) );
            continue;
        }
        unset( $retry_after[ $pub_id ] );
        $retry_dirty = true;
        // Failed acknowledgements are safe to replay. Never create or republish a post.
        wp_remote_request( $url . '?publication_id=eq.' . intval( $event['publication_id'] ) . '&action=eq.' . rawurlencode( $event['action'] ), $options + [
            'method' => 'PATCH', 'body' => wp_json_encode( [ 'delivered_at' => gmdate( 'c' ) ] ),
        ] );
    }
    if ( $retry_dirty ) {
        update_option( 'gfi_review_retry_after', $retry_after, false );
    }
    update_option( 'gfi_review_cursor', count( $events ) === 25 ? end( $events )['publication_id'] : 0, false );
} );
