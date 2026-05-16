FROM golang:1.23-alpine AS builder
WORKDIR /build
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build \
    -ldflags="-s -w -X main.Version=5.0.0" \
    -trimpath \
    -o /gateway ./cmd/main.go

FROM gcr.io/distroless/static:nonroot
COPY --from=builder /gateway /gateway
EXPOSE 80 9091
ENTRYPOINT ["/gateway"]
