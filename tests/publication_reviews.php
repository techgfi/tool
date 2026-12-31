<?php
// Small WordPress contract fixture. No real posts or network requests.
define( 'ABSPATH', __DIR__ );
function add_action( $name, $fn ) {}
function get_post_type( $id ) { return 'job_listing'; }
function get_post_meta( $id, $key, $single ) { return $GLOBALS['meta'][ $key ] ?? ''; }
function get_post_status( $id ) { return $GLOBALS['status']; }
function get_post_status_object( $status ) { return true; }
function is_wp_error( $value ) { return false; }
function wp_update_post( $post, $errors ) { $GLOBALS['status'] = $post['post_status']; return $post['ID']; }
function update_post_meta( $id, $key, $value ) { $GLOBALS['meta'][ $key ] = $value; return true; }
function check_review( $actual ) { if ( ! $actual ) throw new Exception( 'Review assertion failed' ); }

require __DIR__ . '/../wordpress/gfi-publication-reviews.php';
$status = 'publish';
$meta = [
    '_supabase_id' => '5', '_supabase_job_id' => '11', '_supabase_source_table' => 'jobs',
    '_application' => 'https://example.com/job', '_job_expires' => '2027-02-01',
];
$event = [
    'publication_id' => 5, 'job_id' => 11, 'source_table' => 'jobs',
    'job_url' => $meta['_application'], 'action' => 'closed', 'before_values' => [ 'expiry_date' => '2027-02-01' ],
];
foreach ( [ 'job_id' => 10, 'publication_id' => 6, 'source_table' => 'jobs_sustain',
    'action' => 'suspect', 'job_url' => 'other', 'before_values' => [ 'expiry_date' => '2027-01-01' ] ] as $key => $value ) {
    check_review( ! gfi_apply_review( 1, [ $key => $value ] + $event ) && 'publish' === $status );
}
$repair = [ 'action' => 'repair', 'changes' => [ 'min_ex' => 5 ], 'before_values' => [ 'min_ex' => null ] ] + $event;
check_review( gfi_apply_review( 1, $repair ) && $meta['_min_experience'] === '5' );
check_review( gfi_apply_review( 1, $repair ) );
$meta['_min_experience'] = '10';
check_review( ! gfi_apply_review( 1, $repair ) && $meta['_min_experience'] === '10' );
check_review( gfi_apply_review( 1, $event ) && 'expired' === $status );
check_review( gfi_apply_review( 1, $event ) );
check_review( gfi_apply_review( 1, $repair ) && 'expired' === $status );
echo "WordPress review guards passed\n";
