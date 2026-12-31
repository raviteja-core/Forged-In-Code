# Remote state backend using S3 + DynamoDB state locking.
# Bootstrap the state bucket and lock table once per AWS account, then run:
#   terraform init -backend-config="bucket=<STATE_BUCKET>" \
#                  -backend-config="dynamodb_table=<LOCK_TABLE>" \
#                  -backend-config="region=<AWS_REGION>"
terraform {
  backend "s3" {
    key     = "forgerun/staging/terraform.tfstate"
    encrypt = true
  }
}
