output "endpoint" {
  description = "RDS PostgreSQL endpoint (host:port)."
  value       = aws_db_instance.this.endpoint
}

output "address" {
  description = "RDS PostgreSQL hostname."
  value       = aws_db_instance.this.address
}

output "port" {
  description = "RDS PostgreSQL port."
  value       = aws_db_instance.this.port
}

output "database_name" {
  description = "Initial PostgreSQL database name."
  value       = aws_db_instance.this.db_name
}

output "master_user_secret_arn" {
  description = "ARN of the AWS Secrets Manager secret holding the RDS master credentials."
  value       = aws_db_instance.this.master_user_secret[0].secret_arn
}

output "kms_key_arn" {
  description = "KMS key ARN used for RDS encryption at rest."
  value       = aws_kms_key.rds.arn
}

output "resource_id" {
  description = "RDS DbiResourceId for IAM database authentication policies."
  value       = aws_db_instance.this.resource_id
}
