FROM qdrant/qdrant:v1.15.5 AS step
FROM qdrant/qdrant:v1.16.3
COPY --from=step /qdrant/qdrant /qdrant/qdrant-1.15
COPY --chmod=0755 step-storage.sh /qdrant/step-storage.sh
ENTRYPOINT ["/qdrant/step-storage.sh"]
CMD ["./entrypoint.sh"]
