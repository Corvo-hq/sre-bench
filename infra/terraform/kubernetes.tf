variable "kubeconfig" {
  type = string
}

variable "kube_context" {
  type = string
}

provider "kubernetes" {
  config_path    = var.kubeconfig
  config_context = var.kube_context
}

resource "kubernetes_namespace_v1" "build" {
  metadata {
    name   = "sre-bench-build"
    labels = merge(local.labels, { "pod-security.kubernetes.io/enforce" = "restricted" })
  }
}

resource "kubernetes_service_account_v1" "submit" {
  metadata {
    name      = "submit"
    namespace = kubernetes_namespace_v1.build.metadata[0].name
    labels    = local.labels
    annotations = {
      "iam.gke.io/gcp-service-account" = google_service_account.submit.email
    }
  }
}

resource "kubernetes_namespace_v1" "https" {
  metadata {
    name   = "sre-bench-https"
    labels = merge(local.labels, { "pod-security.kubernetes.io/enforce" = "restricted" })
  }
}

resource "terraform_data" "tls" {
  triggers_replace = [
    kubernetes_namespace_v1.https.id,
    filesha256("${path.module}/tls.sh")
  ]
  provisioner "local-exec" {
    command = "bash ./tls.sh"
  }
}

resource "kubernetes_manifest" "gateway" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "Gateway"
    metadata = {
      name      = "sre-bench"
      namespace = kubernetes_namespace_v1.https.metadata[0].name
      labels    = local.labels
    }
    spec = {
      gatewayClassName = "gke-l7-rilb"
      addresses        = [{ type = "NamedAddress", value = google_compute_address.https.name }]
      listeners = [{
        name     = "https"
        protocol = "HTTPS"
        port     = 443
        hostname = "*.sre-bench.test"
        tls = {
          mode            = "Terminate"
          certificateRefs = [{ kind = "Secret", name = "sre-bench-lanes-tls" }]
        }
        allowedRoutes = {
          namespaces = {
            from = "Selector"
            selector = {
              matchExpressions = [{ key = "sre-bench-lane", operator = "In", values = sort(tolist(local.lanes)) }]
            }
          }
        }
      }]
    }
  }
  depends_on = [terraform_data.tls]
}

resource "kubernetes_service_v1" "https_backend" {
  for_each = local.lanes
  lifecycle {
    ignore_changes = [
      metadata[0].annotations["cloud.google.com/neg"],
      metadata[0].annotations["cloud.google.com/neg-status"],
    ]
  }
  metadata {
    name      = "sre-bench-https-frontend"
    namespace = "sre-bench-${each.key}"
    labels    = merge(local.labels, { sre-bench-lane = each.key })
  }
  spec {
    selector = { "opentelemetry.io/name" = "frontend-proxy" }
    port {
      name        = "http"
      port        = 8080
      target_port = 8080
    }
  }
}

resource "kubernetes_manifest" "https_health" {
  for_each = local.lanes
  manifest = {
    apiVersion = "networking.gke.io/v1"
    kind       = "HealthCheckPolicy"
    metadata = {
      name      = "sre-bench-https-frontend"
      namespace = "sre-bench-${each.key}"
      labels    = merge(local.labels, { sre-bench-lane = each.key })
    }
    spec = {
      default = {
        config = {
          type            = "HTTP"
          httpHealthCheck = { portSpecification = "USE_SERVING_PORT", requestPath = "/api/products" }
        }
      }
      targetRef = { group = "", kind = "Service", name = kubernetes_service_v1.https_backend[each.key].metadata[0].name }
    }
  }
}

resource "kubernetes_manifest" "https_route" {
  for_each = local.lanes
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "HTTPRoute"
    metadata = {
      name      = "sre-bench-https"
      namespace = "sre-bench-${each.key}"
      labels    = merge(local.labels, { sre-bench-lane = each.key })
    }
    spec = {
      parentRefs = [{
        name        = kubernetes_manifest.gateway.manifest.metadata.name
        namespace   = kubernetes_namespace_v1.https.metadata[0].name
        sectionName = "https"
      }]
      hostnames = ["${each.key}.sre-bench.test"]
      rules = [{
        matches = concat([{ path = { type = "Exact", value = "/" } }], [
          for path in ["/api", "/_next", "/images", "/cart", "/product", "/checkout"] :
          { path = { type = "PathPrefix", value = path } }
        ])
        backendRefs = [{ name = kubernetes_service_v1.https_backend[each.key].metadata[0].name, port = 8080 }]
      }]
    }
  }
  depends_on = [kubernetes_manifest.https_health]
}

resource "kubernetes_manifest" "https_client" {
  for_each = local.lanes
  manifest = {
    apiVersion = "networking.k8s.io/v1"
    kind       = "NetworkPolicy"
    metadata = {
      name      = "sre-bench-https-client"
      namespace = "sre-bench-${each.key}"
      labels    = merge(local.labels, { sre-bench-lane = each.key })
    }
    spec = {
      podSelector = { matchLabels = { sre-bench-https-client = "true" } }
      policyTypes = ["Egress"]
      egress = [{
        to    = [{ ipBlock = { cidr = "${google_compute_address.https.address}/32" } }]
        ports = [{ protocol = "TCP", port = 443 }]
      }]
    }
  }
}
