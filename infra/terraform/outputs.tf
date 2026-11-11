output "eks_cluster_name" {
  description = "Provisioned EKS cluster name."
  value       = module.eks.cluster_name
}

output "eks_cluster_endpoint" {
  description = "EKS Kubernetes API server endpoint."
  value       = module.eks.cluster_endpoint
}

output "model_registry_bucket" {
  description = "S3 bucket URI for vLLM runai_streamer model weights."
  value       = "s3://${aws_s3_bucket.model_registry.id}"
}

output "karpenter_interruption_queue" {
  description = "SQS interruption queue handling AWS GPU Spot 2-minute notices."
  value       = module.karpenter.queue_name
}

output "kserve_s3_reader_role_arn" {
  description = "Pod Identity IAM role ARN for KServe model pods."
  value       = aws_iam_role.kserve_model_reader.arn
}

