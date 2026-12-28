resource "aws_apigatewayv2_api" "http" {
  count         = local.active ? 1 : 0
  name          = local.prefix
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "proxy" {
  count                  = local.active ? 1 : 0
  api_id                 = aws_apigatewayv2_api.http[0].id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_alias.live["api"].invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
  timeout_milliseconds   = 29000
}

resource "aws_apigatewayv2_route" "proxy" {
  count     = local.active ? 1 : 0
  api_id    = aws_apigatewayv2_api.http[0].id
  route_key = "$default"
  target    = "integrations/${aws_apigatewayv2_integration.proxy[0].id}"
}

resource "aws_lambda_permission" "gateway" {
  count          = local.active ? 1 : 0
  statement_id   = "HttpApi"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.app["api"].function_name
  qualifier      = aws_lambda_alias.live["api"].name
  principal      = "apigateway.amazonaws.com"
  source_arn     = "${aws_apigatewayv2_api.http[0].execution_arn}/*/*"
  source_account = var.aws_account_id
}

resource "aws_apigatewayv2_stage" "http" {
  count       = local.active ? 1 : 0
  api_id      = aws_apigatewayv2_api.http[0].id
  name        = "$default"
  auto_deploy = true
  default_route_settings {
    throttling_rate_limit  = 3
    throttling_burst_limit = 6
  }
  depends_on = [aws_lambda_permission.gateway, aws_apigatewayv2_route.proxy]
}

output "api_origin" {
  value = local.active ? aws_apigatewayv2_api.http[0].api_endpoint : null
}
