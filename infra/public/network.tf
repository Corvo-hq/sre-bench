locals {
  # Global region1 and region2 IPv4 edges. Source: Cloudflare Tunnel required ports.
  tunnel_edge_ips = concat(
    [for x in [167, 67, 57, 107, 27, 7, 227, 47, 37, 77] : "198.41.192.${x}"],
    [for x in [13, 193, 33, 233, 53, 63, 113, 73, 43, 23] : "198.41.200.${x}"],
  )
  namespace_key = "kubernetes.io/metadata.name"
  origins_network = merge(
    { for _, shop in local.shops : shop.namespace => {
      namespace = shop.namespace
      pods      = { "opentelemetry.io/name" = "frontend-proxy" }
      port      = 8080
      caller    = local.proxy
    } },
    {
      signoz = {
        namespace = local.observability
        pods = {
          "app.kubernetes.io/component" = "signoz"
          "app.kubernetes.io/instance"  = "signoz"
          "app.kubernetes.io/name"      = "signoz"
        }
        port   = 8080
        caller = local.proxy
      }
      prometheus = {
        namespace = local.observability
        pods      = { "sre-bench-app" = "prometheus" }
        port      = 9090
        caller    = local.proxy
      }
    }
  )
  all_origins = merge(local.origins_network, { for name, spec in local.demo_network : name => spec if var.expose_demo })
  workloads   = merge({ connector = local.connector, proxy = local.proxy }, var.expose_demo ? { demo = local.demo } : {})
  destinations = {
    connector = merge(
      { for app, port in local.proxy_ports : app => { namespace = local.namespace, pods = local.proxy, port = port } },
      var.expose_demo ? { demo = { namespace = local.namespace, pods = local.demo, port = 8090 } } : {}
    )
    proxy = local.origins_network
    demo  = { for name, spec in local.demo_network : name => spec if var.expose_demo }
  }
}

resource "kubernetes_network_policy_v1" "default_deny" {
  metadata {
    name      = "public-default-deny"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

resource "kubernetes_network_policy_v1" "outbound" {
  for_each = var.deploy_connector ? local.workloads : {}

  metadata {
    name      = "public-${each.key}-egress"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }

  spec {
    pod_selector {
      match_labels = each.value
    }
    policy_types = ["Egress"]

    egress {
      to {
        namespace_selector {
          match_labels = { (local.namespace_key) = "kube-system" }
        }
        pod_selector {
          match_expressions {
            key      = "k8s-app"
            operator = "In"
            values   = ["kube-dns", "node-local-dns"]
          }
        }
      }
      to {
        ip_block {
          cidr = "10.189.0.10/32"
        }
      }
      ports {
        port     = 53
        protocol = "UDP"
      }
      ports {
        port     = 53
        protocol = "TCP"
      }
    }

    dynamic "egress" {
      for_each = local.destinations[each.key]
      content {
        to {
          namespace_selector {
            match_labels = { (local.namespace_key) = egress.value.namespace }
          }
          pod_selector {
            match_labels = egress.value.pods
          }
        }
        ports {
          port     = egress.value.port
          protocol = "TCP"
        }
      }
    }

    dynamic "egress" {
      for_each = {
        for port, ips in { 7844 = local.tunnel_edge_ips, 443 = var.access_key_ips } :
        port => ips if each.key == "connector" || (each.key == "demo" && port == "443")
      }
      content {
        dynamic "to" {
          for_each = egress.value
          content {
            ip_block {
              cidr = "${to.value}/32"
            }
          }
        }
        ports {
          port     = egress.key
          protocol = "TCP"
        }
      }
    }
  }
}

resource "kubernetes_network_policy_v1" "proxy_ingress" {
  count = var.deploy_connector ? 1 : 0

  metadata {
    name      = "public-proxy-ingress"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  spec {
    pod_selector {
      match_labels = local.proxy
    }
    policy_types = ["Ingress"]
    ingress {
      from {
        pod_selector {
          match_labels = local.connector
        }
      }
      dynamic "ports" {
        for_each = local.proxy_ports
        content {
          port     = ports.value
          protocol = "TCP"
        }
      }
    }
  }
}

resource "kubernetes_network_policy_v1" "private_origins" {
  for_each = { for name, origin in local.all_origins : name => origin if var.deploy_connector }

  metadata {
    name      = "public-origin-${each.key}"
    namespace = each.value.namespace
    labels    = local.labels
  }
  spec {
    pod_selector {
      match_labels = each.value.pods
    }
    policy_types = ["Ingress"]
    ingress {
      from {
        namespace_selector {
          match_labels = { (local.namespace_key) = local.namespace }
        }
        pod_selector {
          match_labels = each.value.caller
        }
      }
      ports {
        port     = each.value.port
        protocol = "TCP"
      }
    }
  }

  depends_on = [kubernetes_network_policy_v1.default_deny]
}
