-- name: totals
SELECT period, sum(revenue) / nullif(sum(orders), 0) AS avg_check
FROM ex_check.orders
WHERE tenant = :scope_tenant
GROUP BY period ORDER BY period;

-- name: by_channel
SELECT period, channel, sum(revenue) AS revenue, sum(orders) AS orders
FROM ex_check.orders
WHERE tenant = :scope_tenant
GROUP BY period, channel ORDER BY period, channel;
