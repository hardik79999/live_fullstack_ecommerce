import uuid
from datetime import datetime

from shop.extensions import db


class UserProfileMedia(db.Model):
    __tablename__ = 'user_profile_media'

    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), unique=True, nullable=False)
    image_url = db.Column(db.String(255), nullable=False)

    # 6 mandatory audit fields kept consistent with the existing schema style
    is_active = db.Column(db.Boolean, default=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=db.func.now())

    user = db.relationship(
        'User',
        foreign_keys=[user_id],
        backref=db.backref('profile_media', uselist=False, lazy=True),
        lazy=True,
    )
