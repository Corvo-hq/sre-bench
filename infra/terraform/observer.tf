data "kubernetes_service_v1" "api" {
  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

data "kubernetes_resources" "api_endpoints" {
  api_version    = "discovery.k8s.io/v1"
  kind           = "EndpointSlice"
  namespace      = "default"
  label_selector = "kubernetes.io/service-name=kubernetes"
}

locals {
  observer_image = jsondecode(file("${path.module}/../images.json"))["python:3.13.9-alpine"]
  api_ips = sort(distinct(concat(
    [data.kubernetes_service_v1.api.spec[0].cluster_ip],
    flatten([for slice in data.kubernetes_resources.api_endpoints.objects :
    [for endpoint in slice.endpoints : endpoint.addresses] if slice.addressType == "IPv4"]),
  )))
  observer_objects = flatten([
    yamldecode(templatefile("${path.module}/observer-server.yaml.tftpl", {
      image     = local.observer_image
      code_hash = filesha256("${path.module}/observer.py")
    })),
    [for lane in local.lanes : yamldecode(templatefile("${path.module}/observer-lane.yaml.tftpl", {
      lane    = lane
      api_ips = local.api_ips
    }))]
  ])
}

resource "terraform_data" "observer_material" {
  triggers_replace = [
    terraform_data.tls.id,
    filesha256("${path.module}/observer-material.sh"),
    filesha256("${path.module}/observer.sql")
  ]
  provisioner "local-exec" {
    command = "bash ./observer-material.sh"
  }
}

resource "kubernetes_config_map_v1" "observer" {
  metadata {
    name      = "sre-bench-cpu"
    namespace = "sre-bench-observability"
    labels    = local.labels
  }
  data = { "observer.py" = file("${path.module}/observer.py") }
}

resource "kubernetes_manifest" "observer" {
  for_each = {
    for object in local.observer_objects :
    "${object.kind}/${try(object.metadata.namespace, "_")}/${object.metadata.name}" => object
  }
  manifest   = each.value
  depends_on = [terraform_data.observer_material, kubernetes_config_map_v1.observer]
}

output "observer" {
  value = {
    service_account = "sre-bench-observer"
    token_audience  = "sre-bench-observer"
    cpu_endpoint    = "https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/catalog-cpu"
    workload_status = "https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/workloads/{name}"
    db_secret       = "sre-bench-observer-db"
    ca_configmap    = "sre-bench-gateway-ca"
  }
}
