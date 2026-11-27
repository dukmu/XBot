# Process storage and leases

The process mounts one generic Store service for its data root.
A live session holds its writer lease, and scoped plugin repositories
reuse that lease. See [Persistence](persistence.md).
