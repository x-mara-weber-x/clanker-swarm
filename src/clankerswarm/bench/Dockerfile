# The bench layer over FeatureBench's seaborn image. Root stays the default user (FeatureBench's
# preparation and patch extraction run as it); the swarm runs as `swarm`, via `docker exec -u swarm`.
FROM libercoders/featurebench-specs_seaborn-instance_52738fbb

# uid 1000 is taken in the image (`nonroot`).
RUN useradd -m -u 1001 -s /bin/bash swarm

# Claude Code through the native installer, as `swarm`.
RUN su - swarm -c 'curl -fsSL https://claude.ai/install.sh | bash' \
    && ln -s /home/swarm/.local/bin/claude /usr/local/bin/claude

# The agents' shells see the environment FeatureBench's own agents see.
RUN echo 'source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed' \
    >> /home/swarm/.bashrc && chown swarm:swarm /home/swarm/.bashrc

# clankerswarm in a virtualenv of its own on the image's Python 3.11 (`testbed` is 3.10: untouched).
COPY pyproject.toml README.md /opt/clankerswarm-src/
COPY src /opt/clankerswarm-src/src
RUN /opt/miniconda3/bin/python -m venv /opt/clankerswarm \
    && /opt/clankerswarm/bin/pip install --no-cache-dir /opt/clankerswarm-src \
    && ln -s /opt/clankerswarm/bin/clankerswarm /usr/local/bin/clankerswarm
