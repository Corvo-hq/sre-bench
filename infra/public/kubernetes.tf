resource "kubernetes_namespace_v1" "public" {
  metadata {
    name   = local.namespace
    labels = merge(local.labels, { "pod-security.kubernetes.io/enforce" = "restricted" })
  }

  lifecycle {
    precondition {
      condition     = terraform.workspace == "default"
      error_message = "Use the default workspace of the dedicated k656/public backend."
    }
  }
}

locals {
  node_selector = { "cloud.google.com/gke-nodepool" = "sre-bench-obs" }
  proxy_ports   = { cases = 8080, prometheus = 8081, shop-1 = 8082, shop-2 = 8083, signoz = 8084 }
  result_files  = ["formal-results.html", "product-results.json"]
  site_files    = ["index.html", "mechanisms.json", "pilot-report.html", "report.css", "report.js", "formal-cases.json", "formal-results.html"]
}

resource "kubernetes_config_map_v1" "proxy" {
  count = var.deploy_connector ? 1 : 0

  metadata {
    name      = "public-proxy"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }

  lifecycle {
    precondition {
      condition = try(alltrue([
        for name in local.result_files :
        filesha256("${var.cases_dir}/${name}") == jsondecode(file("${var.cases_dir}/result-checksums.json"))[name]
      ]), false)
      error_message = "Build cases_dir with scripts/public-cases.py and use its result files as generated."
    }
  }

  data = merge(
    { for f in local.site_files : f => file("${var.cases_dir}/${f}") },
    var.public_browsing ? {
      "product-results.json" = try(file("${var.cases_dir}/product-results.json"), null)
    } : {},
    {
      "prometheus.html" = file("${path.module}/prometheus.html")
      "signoz.html"     = templatefile("${path.module}/signoz.html.tftpl", { org_id = var.signoz_org_id == null ? "" : var.signoz_org_id })
      "signoz.js"       = file("${path.module}/signoz.js")
      "proxy.conf"      = templatefile("${path.module}/proxy.conf.tftpl", { prometheus = local.prometheus, signoz = local.signoz, shops = local.shops, full_signoz = var.full_signoz })
    }
  )
}

resource "kubernetes_deployment_v1" "connector" {
  count = var.deploy_connector ? 1 : 0

  metadata {
    name      = "cloudflared"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.connector
  }

  spec {
    replicas = 2
    selector {
      match_labels = local.connector
    }

    template {
      metadata {
        labels = local.connector
      }

      spec {
        automount_service_account_token = false
        node_selector                   = local.node_selector

        toleration {
          key    = "sre-bench-role"
          value  = "observability"
          effect = "NoSchedule"
        }

        security_context {
          run_as_non_root = true
          run_as_user     = 65532
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        container {
          name  = "cloudflared"
          image = "docker.io/cloudflare/cloudflared:2026.11.0@sha256:b94b96edf2c9c4360f8879c8580cfaa99077f19c849ec595ca2f711b27d4f344"
          args  = ["tunnel", "--no-autoupdate", "--protocol", "http2", "--edge-ip-version", "4", "--metrics", "0.0.0.0:2000", "run", "--token-file", "/etc/tunnel/token"]

          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }

          resources {
            requests = { cpu = "50m", memory = "64Mi" }
            limits   = { cpu = "200m", memory = "160Mi" }
          }

          readiness_probe {
            http_get {
              path = "/ready"
              port = 2000
            }
            period_seconds = 5
          }

          volume_mount {
            name       = "token"
            mount_path = "/etc/tunnel"
            read_only  = true
          }
        }

        volume {
          name = "token"
          secret {
            secret_name  = "cloudflared-token"
            default_mode = "0444"
          }
        }
      }
    }
  }

  depends_on = [cloudflare_zero_trust_tunnel_cloudflared_config.public, kubernetes_network_policy_v1.outbound, kubernetes_network_policy_v1.private_origins, kubernetes_network_policy_v1.default_deny]
}

resource "kubernetes_deployment_v1" "proxy" {
  count = var.deploy_connector ? 1 : 0

  metadata {
    name      = "public-proxy"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.proxy
  }

  spec {
    replicas = 2
    strategy {
      type = "RollingUpdate"
      rolling_update {
        max_surge       = "0"
        max_unavailable = "1"
      }
    }
    selector {
      match_labels = local.proxy
    }

    template {
      metadata {
        labels      = local.proxy
        annotations = { "sre-bench-config-sha256" = sha256(jsonencode(kubernetes_config_map_v1.proxy[0].data)) }
      }

      spec {
        automount_service_account_token = false
        node_selector                   = local.node_selector

        toleration {
          key    = "sre-bench-role"
          value  = "observability"
          effect = "NoSchedule"
        }

        security_context {
          run_as_non_root = true
          run_as_user     = 101
          fs_group        = 101
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        container {
          name  = "nginx"
          image = "docker.io/nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8"

          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }

          resources {
            requests = { cpu = "25m", memory = "32Mi" }
            limits   = { cpu = "100m", memory = "96Mi" }
          }

          readiness_probe {
            http_get {
              path = "/"
              port = 8080
            }
          }

          volume_mount {
            name       = "config"
            mount_path = "/etc/nginx/conf.d/default.conf"
            sub_path   = "proxy.conf"
            read_only  = true
          }

          volume_mount {
            name       = "config"
            mount_path = "/srv/cases"
            read_only  = true
          }

          volume_mount {
            name       = "tmp"
            mount_path = "/tmp"
          }
        }

        volume {
          name = "config"
          config_map {
            name = kubernetes_config_map_v1.proxy[0].metadata[0].name
          }
        }

        volume {
          name = "tmp"
          empty_dir {
            size_limit = "32Mi"
          }
        }
      }
    }
  }

  depends_on = [kubernetes_network_policy_v1.outbound, kubernetes_network_policy_v1.private_origins, kubernetes_network_policy_v1.default_deny, kubernetes_service_v1.proxy]
}

resource "kubernetes_service_v1" "proxy" {
  count = var.deploy_connector ? 1 : 0

  metadata {
    name        = "public-proxy"
    namespace   = kubernetes_namespace_v1.public.metadata[0].name
    labels      = local.proxy
    annotations = { "cloud.google.com/neg" = jsonencode({ ingress = false }) }
  }

  spec {
    selector = local.proxy
    dynamic "port" {
      for_each = local.proxy_ports
      content {
        name        = port.key
        port        = port.value
        target_port = port.value
      }
    }
  }
}
