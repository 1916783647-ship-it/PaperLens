"""The image review screen tracks individual crops even before paper confirmation."""

from paperlens.pdf.item_review import prepare_reviews as prepare_bundle
from paperlens.pdf.workspace import Workspace as PaperWorkspace


def prepare_reviews(bundle):
    return prepare_bundle(bundle, separate_children=True)


class ImageWorkspace(PaperWorkspace):
    _prepare = staticmethod(prepare_reviews)
