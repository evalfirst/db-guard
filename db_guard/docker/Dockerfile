# db-guard evaluation engine: PostgreSQL 18 + the db_guard_planner hook.
FROM postgres:18 AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential postgresql-server-dev-18 \
 && rm -rf /var/lib/apt/lists/*
COPY db_guard_planner /src
RUN make -C /src with_llvm=no \
 && make -C /src with_llvm=no install DESTDIR=/out

FROM postgres:18
COPY --from=build /out/ /
CMD ["postgres", \
     "-c", "session_preload_libraries=db_guard_planner", \
     "-c", "autovacuum=off", \
     "-c", "fsync=off", \
     "-c", "full_page_writes=off"]
