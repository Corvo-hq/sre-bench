resource "google_compute_address" "https" {
  name         = "${local.name}-https"
  address_type = "INTERNAL"
  purpose      = "SHARED_LOADBALANCER_VIP"
  subnetwork   = local.subnet
  description  = "K656 sre-bench=true; regional HTTPS Gateway"
  labels       = local.labels
}

resource "google_dns_managed_zone" "private" {
  name        = "${local.name}-private"
  dns_name    = "sre-bench.test."
  description = "K656 sre-bench=true; private lane DNS"
  visibility  = "private"
  labels      = local.labels

  private_visibility_config {
    networks {
      network_url = local.network
    }
  }
}

resource "google_dns_record_set" "lane" {
  for_each     = local.lanes
  name         = "${each.key}.${google_dns_managed_zone.private.dns_name}"
  managed_zone = google_dns_managed_zone.private.name
  type         = "A"
  ttl          = 60
  rrdatas      = [google_compute_address.https.address]
}

output "https_address" {
  value = google_compute_address.https.address
}
