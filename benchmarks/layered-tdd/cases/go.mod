// Keeps case overlays and oracles out of the root module's ./...; they are
// copied into a materialized project and compiled there.
module benchmark.local/order-service-cases

go 1.23
