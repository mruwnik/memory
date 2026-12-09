FROM qdrant/qdrant:v1.15.5 AS step
FROM qdrant/qdrant:v1.16.3
COPY --from=step /qdrant/qdrant /qdrant/qdrant-1.15
COPY step-storage.sh /qdrant/step-storage.sh
ENTRYPOINT ["/qdrant/step-storage.sh"]
CMD ["./entrypoint.sh"]
