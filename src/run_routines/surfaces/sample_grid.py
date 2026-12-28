"""Sample the registered quadrature for qcp_dens ESP --read-grid."""

import json
import sys
from pathlib import Path

def sample(checkpoint, setup, output, kld_output=None):
    # Load the scientific backend in the density worker environment.
    from qcp_density_operations.density_checkpoint import density_package_metadata, write_density_checkpoint
    from qcp_density_operations.density_eval import DensityEvaluator
    from qcp_density_operations.density_eval.grid_cache import file_digest, save_grid
    from qcp_density_operations.grid_settings import MolecularGridSettings
    from qcp_density_operations.objects.density_grid import load_molecule

    # Validate the checkpoint and grid before converting stockholder samples to ESP format.
    config = json.loads(Path(setup).read_text())
    rule = MolecularGridSettings.model_validate(config["grid"])
    if source := config.get("density_file"):
        from qcp_density_operations.eval_KLD.checkpoint import read_samples
        grid, density = read_samples(source, checkpoint, rule)
        save_grid(output, file_digest(checkpoint), grid.points, grid.weights, density)
        return

    # Use the same molecular geometry, quadrature settings and density evaluator as ESP.
    molecule = load_molecule(checkpoint)
    grid = rule.build(molecule, store=kld_output is not None)
    evaluator = DensityEvaluator(molecule, max_threads=config["threads"])
    density = evaluator.evaluate(grid.points)

    # Bind the sampled density to the exact wave function consumed by the ESP worker.
    digest = file_digest(checkpoint)
    save_grid(output, digest, grid.points, grid.weights, density)

    # KLD needs the atomic shells and provenance in addition to the same ordered density samples.
    if kld_output is not None:
        metadata = density_package_metadata("qcp_density_operations")
        metadata["backend"] = evaluator.backend
        write_density_checkpoint(molecule, grid, density, rule.model_dump(), digest, metadata, output=Path(kld_output))


if __name__ == "__main__":
    sample(*sys.argv[1:])
