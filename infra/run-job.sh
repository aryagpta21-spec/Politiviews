#!/bin/bash
# Start a PolitiViews job on AWS Fargate, wait for it, and show its log. Run in AWS CloudShell:
#   infra/run-job.sh refresh   clear the sites' caches and load every API answer once
#   infra/run-job.sh daily     run the nightly update now (only changed bills are reprocessed)
#   infra/run-job.sh daily-full    the same, but rescan every bill
#   infra/run-job.sh weekly    collect Said quotes now (add people to limit it: infra/run-job.sh weekly r,aoc)
#   infra/run-job.sh setup     fill an empty Aurora from the repository (a new account, or after a reset)
#   infra/run-job.sh test-alert    a job that fails on purpose, to check the failure email arrives
#   infra/run-job.sh last      show the log of the most recent job (e.g. last night's) without starting one
set -euo pipefail
job="${1:-}"
case "$job" in refresh|daily|daily-full|weekly|setup|test-alert|last) ;; *) sed -n '2,10p' "$0"; exit 1 ;; esac
export AWS_REGION="${AWS_REGION:-us-east-1}"

out() { aws cloudformation describe-stacks --stack-name PolitiViews-Data \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
cluster=$(out JobsCluster); subnets=$(out JobsSubnets); sg=$(out JobsSecurityGroup); logs=$(out JobLogGroup)
net="awsvpcConfiguration={subnets=[$subnets],securityGroups=[$sg],assignPublicIp=ENABLED}"

if [ "$job" = last ]; then
  # --limit (not --max-items, which adds a "None" paging line to the output)
  stream=$(aws logs describe-log-streams --log-group-name "$logs" --order-by LastEventTime --descending \
             --limit 1 --query 'logStreams[0].logStreamName' --output text | head -n 1)
  [ -n "$stream" ] && [ "$stream" != None ] || { echo "No job has run yet."; exit 0; }
  echo "Most recent job: $stream"
  aws logs tail "$logs" --log-stream-names "$stream" --since 7d --format short
  exit 0
fi

case "$job" in
  weekly) task=$(out WeeklyTaskArn); prefix=weekly/job
          people="${2:-}"
          if [ -n "$people" ]; then
            [[ "$people" =~ ^[a-z0-9_-]+(,[a-z0-9_-]+)*$ ]] || { echo "People must be ids separated by commas, like r,aoc"; exit 1; }
            overrides="{\"containerOverrides\":[{\"name\":\"job\",\"command\":[\"weekly\",\"--people\",\"$people\"]}]}"
          else
            overrides='{}'
          fi ;;
  daily)  task=$(out DailyTaskArn);  overrides='{}' ; prefix=daily/job ;;
  daily-full) task=$(out DailyTaskArn); overrides='{"containerOverrides":[{"name":"job","command":["daily","--full-scan"]}]}'; prefix=daily/job ;;
  *)      task=$(out DailyTaskArn);  overrides="{\"containerOverrides\":[{\"name\":\"job\",\"command\":[\"$job\"]}]}"; prefix=daily/job ;;
esac

echo "Starting '$job'..."
arn=$(aws ecs run-task --cluster "$cluster" --task-definition "$task" --launch-type FARGATE \
        --network-configuration "$net" --overrides "$overrides" --query 'tasks[0].taskArn' --output text)
id="${arn##*/}"
echo "Task $id is running. This can take a few minutes (daily and weekly take longer). Waiting..."
aws ecs wait tasks-stopped --cluster "$cluster" --tasks "$arn" || true
while [ "$(aws ecs describe-tasks --cluster "$cluster" --tasks "$arn" --query 'tasks[0].lastStatus' --output text)" != "STOPPED" ]; do
  sleep 30   # the built-in wait gives up after 10 minutes; long jobs keep going
done

echo "----- log -----"
aws logs tail "$logs" --log-stream-names "$prefix/$id" --since 1d --format short || echo "(no log yet)"
echo "---------------"
code=$(aws ecs describe-tasks --cluster "$cluster" --tasks "$arn" --query 'tasks[0].containers[0].exitCode' --output text)
reason=$(aws ecs describe-tasks --cluster "$cluster" --tasks "$arn" --query 'tasks[0].stoppedReason' --output text)
if [ "$code" = "0" ]; then echo "'$job' finished successfully."; else echo "'$job' failed (exit code $code; $reason)."; exit 1; fi
