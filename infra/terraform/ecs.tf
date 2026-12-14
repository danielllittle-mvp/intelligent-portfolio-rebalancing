# API and workflow worker on ECS Fargate, in private subnets.

resource "aws_ecr_repository" "app" {
  name                 = var.project
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
}

locals {
  common_env = [
    { name = "DB_HOST", value = aws_db_instance.postgres.address },
    { name = "DB_NAME", value = "copilot" },
    { name = "COGNITO_USER_POOL_ID", value = aws_cognito_user_pool.users.id },
    { name = "COGNITO_CLIENT_ID", value = aws_cognito_user_pool_client.app.id },
    { name = "AWS_REGION", value = var.region },
    { name = "LOCAL_MODEL_URL", value = "http://${aws_instance.model.private_ip}:11434" },
    { name = "LOCAL_MODEL", value = "ollama/${var.local_model}" },
    { name = "EXTERNAL_MODEL", value = var.external_model },
    { name = "ALLOWED_HOSTS", value = "${aws_lb.api.dns_name},${aws_lb.api.dns_name}:*" },
  ]
  common_secrets = [
    { name = "DB_CREDENTIALS", valueFrom = aws_secretsmanager_secret.db.arn },
  ]
  log_config = {
    logDriver = "awslogs"
    options = {
      awslogs-group         = aws_cloudwatch_log_group.app.name
      awslogs-region        = var.region
      awslogs-stream-prefix = "app"
    }
  }
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${var.project}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name             = "api"
    image            = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
    command          = ["uvicorn", "copilot.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
    portMappings     = [{ containerPort = 8000 }]
    environment      = local.common_env
    secrets          = local.common_secrets
    logConfiguration = local.log_config
  }])
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${var.project}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name             = "worker"
    image            = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
    command          = ["python", "-m", "copilot.workflow.worker"]
    environment      = local.common_env
    secrets          = local.common_secrets
    logConfiguration = local.log_config
  }])
}

resource "aws_ecs_service" "api" {
  name            = "api"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.api.arn
  desired_count   = var.desired_count
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = module.vpc.private_subnets
    security_groups = [aws_security_group.app.id]
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }
  depends_on = [aws_lb_listener.http]
}

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = var.desired_count
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = module.vpc.private_subnets
    security_groups = [aws_security_group.app.id]
  }
}
