"""dastor: an experimental DAS data server built on DASCore."""

from importlib.metadata import version as _version

from dastor.client import Client

# Set from the git tag when the package is built (see pyproject.toml).
__version__ = _version("dastor")


def view(source, annotations=None, **kwargs):
    """
    Show a spool, a patch or a directory of DAS files in the viewer.

    The last line of a notebook cell shows it. See `dastor.notebook.Viewer`
    for the parameters.

    Returns
    -------
    dastor.notebook.Viewer
        The viewer, served from a thread of this process.

    Examples
    --------
    >>> import dascore as dc
    >>> import dastor
    >>> viewer = dastor.view(dc.get_example_patch())
    >>> sets = viewer.annotations()  # what was drawn, as DASCore sets
    >>> viewer.close()
    """
    # Imported here: the client alone needs none of the server.
    from dastor.notebook import view  # noqa: PLC0415

    return view(source, annotations, **kwargs)


__all__ = ["Client", "view"]
