output "api_url" {
  value = aws_apigatewayv2_stage.default.invoke_url
}

output "user_pool_id" {
  value = aws_cognito_user_pool.users.id
}

output "user_pool_client_id" {
  value = aws_cognito_user_pool_client.web.id
}

output "receipts_bucket" {
  value = aws_s3_bucket.receipts.id
}

output "table" {
  value = aws_dynamodb_table.receipts.name
}

output "alerts_topic" {
  value = aws_sns_topic.alerts.arn
}
