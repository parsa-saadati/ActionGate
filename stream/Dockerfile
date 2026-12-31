FROM golang:1.25-alpine AS build
ENV CGO_ENABLED=0
WORKDIR /src
COPY . .
RUN go test ./... && go build -trimpath -o /relay ./cmd/relay && go build -trimpath -o /receiver ./cmd/receiver
FROM alpine:3.22
COPY --from=build /relay /receiver /
RUN mkdir /data && chown 65532 /data
USER 65532
ENTRYPOINT ["/relay"]
